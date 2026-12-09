#!/usr/bin/env bash
# Configure per-submodule remotes that .gitmodules can't express:
#
#   vendor/protomq                fetch origin <- adafruit/protomq
#                                 push  origin -> tyeth/protomq (fork) ONLY
#   vendor/wippersnapper-arduino  fetch origin <- adafruit/Adafruit_Wippersnapper_Arduino
#                                 push  origin -> tyeth/adafruit-Adafruit_Wippersnapper_Arduino (fork) ONLY
#
# Why: both upstream repos are adafruit/*, where the maintainer's token has
# push/admin rights. A bare `git push` inside a submodule must never land on
# upstream without a PR, so each origin gets a single push URL pointing at the
# personal fork. Changes reach adafruit/* only through a deliberate PR.
# We push to the fork rather than a dummy `no_push` URL so that the normal
# "commit in the submodule, push, open a PR" flow still works.
# Note: tyeth/protomq sits in the AdafruitInternalDev/protomq fork network, not
# adafruit/protomq's, so a GitHub PR to adafruit/protomq has to come from a
# branch in adafruit/protomq's own network (pushed explicitly, by URL).
#
# Run once after `git submodule update --init`. Safe to re-run.

set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$repo_root"

# ── helpers ──────────────────────────────────────────────────────────────────
require_initialised() {
    local path="$1"
    if ! git submodule status "$path" >/dev/null 2>&1; then
        echo "$path is not initialised. Run: git submodule update --init --recursive" >&2
        exit 1
    fi
}

set_origin_push_to_fork() {
    local sub="$1" fork="$2"
    # Point origin's fetch URL at whatever .gitmodules says (upstream), in
    # case this clone predates a .gitmodules URL change.
    git submodule sync --quiet -- "$sub"
    # Replace any existing push URLs (older versions of this script set two,
    # one of them upstream) with exactly one: the fork.
    git -C "$sub" config --unset-all remote.origin.pushurl 2>/dev/null || true
    git -C "$sub" config remote.origin.pushurl "$fork"
    echo "  origin fetch: $(git -C "$sub" remote get-url origin)"
    echo "  origin push:"
    git -C "$sub" remote get-url --push --all origin | sed 's/^/    /'
}

drop_remote() {
    local sub="$1" name="$2"
    # Older versions of this script added a fetch-only `upstream` remote. It is
    # redundant now origin fetches from upstream, and `git push upstream`
    # would bypass the fork, so remove it.
    if git -C "$sub" remote | grep -qxF "$name"; then
        git -C "$sub" remote remove "$name"
        echo "  removed redundant remote '$name'"
    fi
}

# ── vendor/protomq ───────────────────────────────────────────────────────────
echo "vendor/protomq"
require_initialised vendor/protomq
set_origin_push_to_fork vendor/protomq \
    https://github.com/tyeth/protomq.git

# ── vendor/wippersnapper-arduino ─────────────────────────────────────────────
echo "vendor/wippersnapper-arduino"
require_initialised vendor/wippersnapper-arduino
set_origin_push_to_fork vendor/wippersnapper-arduino \
    https://github.com/tyeth/adafruit-Adafruit_Wippersnapper_Arduino.git
drop_remote vendor/wippersnapper-arduino upstream

echo
echo "Done."
