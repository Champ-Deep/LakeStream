#!/bin/sh
set -e

if [ "$SERVICE_MODE" = "adapter" ]; then
    # ChampSet adapter: stateless. The data layer (/api/v1) has its own database.
    if [ -n "$DATA_LAYER_DATABASE_URL" ]; then
        python -m src.datalayer.db
    fi
    echo "=== Starting ChampSet adapter on port ${PORT:-8080} ==="
    exec uvicorn src.adapter.app:app --host 0.0.0.0 --port "${PORT:-8080}"
fi

echo "=== Running database migrations ==="
timeout 660 python -m src.db.migrate || echo "WARNING: Migrations failed or timed out, continuing anyway..."

if [ "$SERVICE_MODE" = "worker" ]; then
    echo "=== Starting ARQ worker ==="
    exec python -m arq src.queue.worker.WorkerSettings
else
    echo "=== Starting API server on port ${PORT:-8080} ==="
    exec uvicorn src.server:app --no-proxy-headers --host 0.0.0.0 --port "${PORT:-8080}"
fi
