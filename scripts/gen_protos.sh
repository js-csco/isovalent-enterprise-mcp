#!/usr/bin/env bash
# Regenerate the Hubble Observer API stubs from proto/ (copied from cilium/cilium api/v1).
# Generated code is committed so the image build and tests need no protoc.
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=src/isovalent_mcp/hubble/_proto
rm -rf "$OUT" && mkdir -p "$OUT"
python -m grpc_tools.protoc -I proto \
  --python_out="$OUT" --pyi_out="$OUT" --grpc_python_out="$OUT" \
  proto/flow/flow.proto proto/relay/relay.proto proto/observer/observer.proto
# protoc emits top-level imports ("from flow import flow_pb2"); make them package-relative.
find "$OUT" -name '*.py*' -exec sed -i -E \
  's/^from (flow|relay|observer)([. ])/from isovalent_mcp.hubble._proto.\1\2/' {} +
touch "$OUT/__init__.py" "$OUT/flow/__init__.py" "$OUT/relay/__init__.py" "$OUT/observer/__init__.py"
echo "generated into $OUT"
