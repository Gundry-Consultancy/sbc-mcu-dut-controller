#!/usr/bin/env bash
# Regenerate the protobuf descriptor sets the display / sender tests encode with.
# Needs git + protoc (>= 3.15, proto3 optional). Run from anywhere:
#   tests/fixtures/protos/regen.sh
# Sources (keep MANIFEST.json in step when bumping a pin):
#   api-v2 alpha.6  Wippersnapper_Protobuf 7e536f8 (#247 merge = api-v2, 2026-12-09)
#   api-v2 alpha.5  Wippersnapper_Protobuf 0b22433 (#246 head)
#   v1              protoMQ protobufs-v1 (vendor/protomq @ 9e2e1bf, adafruit/protomq main)
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
git clone -q https://github.com/adafruit/Wippersnapper_Protobuf.git "$work/pb"
git clone -q https://github.com/adafruit/protomq.git "$work/protomq"
for pin in "alpha.6 7e536f8dda59b940c2993d9f2e1ca38c68bb2dd8" \
           "alpha.5 0b22433bef7655042d49152670fbc0afad296e13"; do
  set -- $pin
  git -C "$work/pb" checkout -q "$2"
  protoc -I "$work/pb/proto/wippersnapper" --include_imports \
    --descriptor_set_out="$here/api-v2-$1-${2:0:7}.desc" signal.proto
done
git -C "$work/protomq" checkout -q 9e2e1bf30f38e5b4cb86e8204ed20185ed7dfd99
protoc -I "$work/protomq/protobufs-v1" --include_imports \
  --descriptor_set_out="$here/v1-protomq-9e2e1bf.desc" signal.proto description.proto
echo "regenerated descriptor sets in $here"
