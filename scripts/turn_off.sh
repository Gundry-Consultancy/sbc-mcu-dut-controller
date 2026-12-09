#!/usr/bin/env bash
#
# turn_off.sh <channel 0-7> [off_hold_seconds] [post_off_seconds]
#
# Power a solenoid-hub USB port OFF. The solenoid presses the hub port's soft
# power button: a SHORT press turns the port ON (idempotent), a LONG press turns
# it OFF. So the OFF first puts the latch in a known state, then sends one
# isolated long press:
#
#   1. short press x N   → ON, ON (normalise to the known-ON state;
#                          N = $HIL_SOLENOID_NORMALISE_PRESSES, default 2,
#                          $HIL_SOLENOID_NORMALISE_GAP_S apart, default 3.0)
#   2. wait              → $HIL_SOLENOID_PRE_OFF_WAIT_S (default 3.0), so the
#                          hub never reads the presses as one gesture
#   3. ONE long press    → the OFF (off_hold_seconds, default
#                          $HIL_SOLENOID_OFF_HOLD_S or 3.0)
#   4. wait              → post_off_seconds (default = the hold) so the port
#                          fully depowers (capacitors discharge)
#
# Every press is the CLI's `port_on <ch> --on-duration <s>`: one plain HIGH
# pulse. The CLI's own `port_off` is NOT used: it always sends a short press
# 0.5 s before the hold (short-then-long), which this sequence replaces. Works
# with every deployed solenoid_hub_cli.py.
#
# This script only SENDS the OFF. Check the device actually left the bus
# (e.g. `test -e /dev/serial/by-path/...`); the controller does, and fails
# with "power-off had no effect" when it did not.
#
# A long hold (e.g. `turn_off.sh 4 10`) is the most reliable way to clear a
# wedged native-USB board. Resolves the CLI relative to this script's real
# location (follows symlinks, e.g. ~/turn_off.sh -> repo scripts/), falling
# back to the /opt/hil/ deploy path.

set -euo pipefail

usage() {
    echo "usage: $(basename "$0") <channel 0-7> [off_hold_seconds] [post_off_seconds]" >&2
    exit 2
}

ch="${1:-}"
[ -n "$ch" ] || usage
hold="${2:-${HIL_SOLENOID_OFF_HOLD_S:-3.0}}"
post="${3:-$hold}"
on_s="${HIL_SOLENOID_ON_PRESS_S:-0.2}"
presses="${HIL_SOLENOID_NORMALISE_PRESSES:-2}"
gap="${HIL_SOLENOID_NORMALISE_GAP_S:-3.0}"
pre="${HIL_SOLENOID_PRE_OFF_WAIT_S:-3.0}"

here="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cli="$here/solenoid_hub_cli.py"
[ -f "$cli" ] || cli="/opt/hil/solenoid_hub_cli.py"

for ((i = 1; i <= presses; i++)); do
    [ "$i" -gt 1 ] && sleep "$gap"
    python3 "$cli" port_on "$ch" --on-duration "$on_s"   # short press = ON
done
[ "$presses" -gt 0 ] && sleep "$pre"
python3 "$cli" port_on "$ch" --on-duration "$hold"       # ONE long press = OFF
sleep "$post"
