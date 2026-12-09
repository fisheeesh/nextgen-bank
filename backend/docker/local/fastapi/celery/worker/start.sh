#!/bin/bash

set -o errexit

set -o nounset

set -o pipefail

python -c "from app.core.ml.cleanup import cleanup_mlflow_runs; cleanup_mlflow_runs()"

exec watchfiles \
    --filter python \
    --target-type command \
    "celery -A app.core.celery_app worker -Q nextgen_tasks,ml_tasks -l INFO" \
    /src
