#!/usr/bin/env bash
# Docker-free Lambda bundle for Python 3.12 / ARM64 (Graviton).
# The python3.12 runtime is Amazon Linux 2023 (glibc 2.34), so manylinux_2_28 wheels are valid.
# Output: build/lambda/ (consumed by infra/app.py via the lambda_asset_path context).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/build/lambda"
REQS="$ROOT/build/requirements-lambda.txt"

rm -rf "$OUT"
mkdir -p "$OUT"

# Runtime dependencies only: no dev, test or CDK packages.
uv export --project "$ROOT" --frozen --no-dev --no-group infra --no-emit-project \
  --no-hashes --format requirements-txt > "$REQS"

uv pip install \
  --target "$OUT" \
  --python-version 3.12 \
  --python-platform aarch64-manylinux_2_28 \
  --only-binary=:all: \
  --no-compile \
  -r "$REQS"

cp -R "$ROOT/src/trading_app" "$OUT/trading_app"

# Trim weight that never runs in Lambda.
find "$OUT" -type d -name "__pycache__" -prune -exec rm -rf {} +
find "$OUT" -type d \( -path "*/pandas/tests" -o -path "*/numpy/*/tests" -o -path "*/numpy/tests" \) \
  -prune -exec rm -rf {} +
rm -rf "$OUT"/bin

echo "Lambda bundle: $(du -sh "$OUT" | cut -f1) in $OUT"
