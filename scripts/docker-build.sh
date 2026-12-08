#!/usr/bin/env bash
# Builds the web app's image as ansibleinventorycmdb, with the footer naming the current commit.
set -euo pipefail
cd "$(dirname "$0")/.."
docker build --build-arg AIC_COMMIT_SHA="$(git rev-parse --short HEAD)" -t ansibleinventorycmdb "$@" .
