#!/bin/bash

set -euo pipefail

if [ -z "${DIGITAL_OCEAN_IP_ADDRESS:-}" ]; then
    echo "Error: DIGITAL_OCEAN_IP_ADDRESS not defined"
    exit 1
fi

if [ ! -f ./.envs/.env.production ]; then
    echo "Error: .envs/.env.production not found (copy .envs/.env.production.example and fill it in)"
    exit 1
fi

SERVER="root@${DIGITAL_OCEAN_IP_ADDRESS}"

cleanup_local() {
    echo "Cleaning up local temporary files..."
    rm -f ./project.tar
}

trap cleanup_local EXIT

echo "Creating project archive..."
git archive --format tar --output ./project.tar main

echo "Uploading project and production env... Please be patient."
rsync -avz --progress ./project.tar "${SERVER}:/tmp/project.tar"
rsync -avz ./.envs/.env.production "${SERVER}:/tmp/nextgen.env.production"

echo "Building and deploying on the server..."

ssh -o StrictHostKeyChecking=accept-new "${SERVER}" <<'ENDSSH'

set -euo pipefail

APP_DIR=/opt/nextgen-bank

cleanup_remote() {
    echo "Cleaning up remote temporary files..."
    rm -f /tmp/project.tar /tmp/nextgen.env.production
}

trap cleanup_remote EXIT

echo "Extracting project to $APP_DIR"
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/.envs"
tar -xf /tmp/project.tar -C "$APP_DIR"
install -m 600 /tmp/nextgen.env.production "$APP_DIR/.envs/.env.production"

docker network inspect nextgen_prod_nw >/dev/null 2>&1 || docker network create nextgen_prod_nw

echo "Building and starting containers..."
docker compose -f "$APP_DIR/production.yml" up --build -d --remove-orphans

echo "Pruning dangling images..."
docker image prune -f

ENDSSH

echo "Deployment completed successfully."
