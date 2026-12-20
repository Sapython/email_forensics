#!/usr/bin/env bash
# Regenerate the shared Python gRPC stubs from contracts/email_forensics.proto.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROTO_DIR="$ROOT_DIR/contracts"
PROTO_FILE="$PROTO_DIR/email_forensics.proto"
OUT_DIR="$ROOT_DIR/packages/contracts/email_forensics_contracts/generated"

mkdir -p "$OUT_DIR"
touch "$OUT_DIR/__init__.py"

cd "$ROOT_DIR"
uv run --with grpcio-tools python -m grpc_tools.protoc \
  -I "$PROTO_DIR" \
  --python_out="$OUT_DIR" \
  --grpc_python_out="$OUT_DIR" \
  "$PROTO_FILE"

# protoc emits a top-level import for the sibling generated module. Make it
# relative so the generated code works inside the installed package.
python3 - "$OUT_DIR/email_forensics_pb2_grpc.py" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
text = path.read_text()
old = "import email_forensics_pb2 as email__forensics__pb2"
new = "from . import email_forensics_pb2 as email__forensics__pb2"
if old not in text:
    raise SystemExit(f"expected import not found in {path}")
path.write_text(text.replace(old, new, 1))
PY

echo "Generated stubs in $OUT_DIR"
