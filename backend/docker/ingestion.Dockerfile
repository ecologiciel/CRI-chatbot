ARG BASE_IMAGE
FROM ${BASE_IMAGE}

COPY --chown=cri:cri backend/app/workers/ingestion.py /app/app/workers/ingestion.py
COPY --chown=cri:cri backend/app/services/rag/ingestion.py /app/app/services/rag/ingestion.py
COPY --chown=cri:cri backend/app/scripts/worker_heartbeat.py /app/app/scripts/worker_heartbeat.py

HEALTHCHECK --interval=15s --timeout=5s --start-period=90s --retries=3 \
    CMD ["python", "-m", "app.scripts.worker_heartbeat", "ingestion"]
