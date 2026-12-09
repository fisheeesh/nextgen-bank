#!/bin/bash

set -o errexit
set -o nounset
set -o pipefail

exec celery -A app.core.celery_app beat \
    --scheduler=celery.beat.PersistentScheduler \
    --schedule=/tmp/celerybeat-schedule \
    -l INFO
