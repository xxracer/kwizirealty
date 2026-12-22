#!/usr/bin/env bash
# Local read-only sandbox: reads production data, blocks every write.
set -euo pipefail
cd "$(dirname "$0")"
export READ_ONLY=1
exec .venv/bin/python -m uvicorn server:app --host 127.0.0.1 --port "${PORT:-8601}" --reload
