#!/bin/sh
set -e

echo "=== Running database migrations ==="
timeout 660 python -m src.db.migrate || {
    echo "ERROR: The database is not up to date, so LakeStream does not start. See the line above." >&2
    exit 1
}

echo "=== Starting server on port ${PORT:-8080} ==="
exec uvicorn src.server:app --no-proxy-headers --host 0.0.0.0 --port "${PORT:-8080}"
