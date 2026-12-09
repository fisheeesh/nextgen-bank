#!/bin/bash

set -o errexit
set -o nounset
set -o pipefail

exec celery -A app.core.celery_app -b "${CELERY_BROKER_URL}" flower \
    --address=0.0.0.0 \
    --port=5555 \
    --basic_auth="${CELERY_FLOWER_USER}:${CELERY_FLOWER_PASSWORD}"
