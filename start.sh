#!/bin/sh
set -e

echo "=== Running database migrations ==="
timeout 660 python -m src.db.migrate || echo "WARNING: Migrations failed or timed out, continuing anyway..."

echo "=== Starting server on port ${PORT:-8080} ==="
exec uvicorn src.server:app --no-proxy-headers --host 0.0.0.0 --port "${PORT:-8080}"
