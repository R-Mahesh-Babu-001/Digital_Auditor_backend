#!/usr/bin/env bash
set -euo pipefail

DATA_ROOT="${DATA_DIR:-/app/data}"
mkdir -p "${DATA_ROOT}/chroma" "${DATA_ROOT}/documents" "${DATA_ROOT}/attachments"

exec uvicorn app.main:app --host 0.0.0.0 --port 8000
