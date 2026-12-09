#!/bin/bash

set -o errexit
set -o nounset
set -o pipefail

# ! only the api container migrates, workers sharing this image would otherwise race on a fresh database
alembic upgrade head

exec gunicorn app.main:app \
    --workers 4 \
    --worker-class uvicorn.workers.UvicornWorker \
    --bind 0.0.0.0:8000 \
    --timeout 120 \
    --graceful-timeout 30 \
    --access-logfile - \
    --error-logfile - \
    --log-level info \
    --forwarded-allow-ips "*"
