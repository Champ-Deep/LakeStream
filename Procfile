release: python -m src.db.migrate
web: uvicorn src.server:app --no-proxy-headers --host 0.0.0.0 --port $PORT
worker: arq src.queue.worker.WorkerSettings
