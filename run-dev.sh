#!/usr/bin/env bash
#
# run-dev.sh — Launch the AWX Job Search container for local development.
#
# There's no shared AWX credential to configure anymore — each user logs in
# with their own AWX username/password through the app's /login page, and
# every AWX API call is made as that user. This script just prompts for the
# AWX URL and bind-mounts this project directory into the container so code
# changes are picked up immediately (Flask debug/reload).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$SCRIPT_DIR/application"
IMAGE_NAME="awx-job-search:dev"
CONTAINER_NAME="awx-job-search-dev"
DEFAULT_PORT="8080"

command -v docker >/dev/null 2>&1 || { echo "docker is required but not found in PATH." >&2; exit 1; }

echo "== AWX Job Search — local dev launcher =="
echo

# --- AWX connection details ---------------------------------------------
read -rp "AWX URL (e.g. https://awx.example.com): " AWX_HOST
while [ -z "$AWX_HOST" ]; do
  read -rp "AWX URL cannot be empty, please enter it: " AWX_HOST
done

read -rp "Skip TLS certificate verification (self-signed AWX cert)? [y/N]: " SKIP_TLS
SKIP_TLS=${SKIP_TLS:-N}
if [[ "$SKIP_TLS" =~ ^[Yy] ]]; then
  AWX_VERIFY_SSL="false"
else
  AWX_VERIFY_SSL="true"
fi

read -rp "Local port to expose [$DEFAULT_PORT]: " HOST_PORT
HOST_PORT=${HOST_PORT:-$DEFAULT_PORT}

# --- Optional proxy configuration -----------------------------------------
# Needed if docker build/run must reach the network (pip install, AWX API)
# through a corporate proxy. Leave blank if no proxy is required.
read -rp "HTTP(S) proxy URL, if required (e.g. http://proxy.example.com:8080) [none]: " PROXY_URL
PROXY_URL=${PROXY_URL:-}

read -rp "NO_PROXY hosts to bypass the proxy for [localhost,127.0.0.1]: " NO_PROXY_HOSTS
NO_PROXY_HOSTS=${NO_PROXY_HOSTS:-localhost,127.0.0.1}

# --- Build image if it doesn't exist yet, or on request -------------------
REBUILD="n"
if docker image inspect "$IMAGE_NAME" >/dev/null 2>&1; then
  read -rp "Image '$IMAGE_NAME' already exists. Rebuild it? [y/N]: " REBUILD
  REBUILD=${REBUILD:-N}
else
  REBUILD="y"
fi

BUILD_PROXY_ARGS=()
if [ -n "$PROXY_URL" ]; then
  BUILD_PROXY_ARGS+=(
    --build-arg "HTTP_PROXY=$PROXY_URL"
    --build-arg "HTTPS_PROXY=$PROXY_URL"
    --build-arg "http_proxy=$PROXY_URL"
    --build-arg "https_proxy=$PROXY_URL"
    --build-arg "NO_PROXY=$NO_PROXY_HOSTS"
    --build-arg "no_proxy=$NO_PROXY_HOSTS"
  )
fi

if [[ "$REBUILD" =~ ^[Yy] ]]; then
  echo "Building $IMAGE_NAME ..."
  docker build "${BUILD_PROXY_ARGS[@]+"${BUILD_PROXY_ARGS[@]}"}" -f "$SCRIPT_DIR/Dockerfile" -t "$IMAGE_NAME" "$SCRIPT_DIR"
fi

# --- Clean up any previous dev container with the same name ---------------
if docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER_NAME"; then
  echo "Removing existing container '$CONTAINER_NAME' ..."
  docker rm -f "$CONTAINER_NAME" >/dev/null
fi

SECRET_KEY="$(openssl rand -hex 16 2>/dev/null || echo dev-secret-key)"

echo
echo "Starting $CONTAINER_NAME on http://localhost:${HOST_PORT} ..."
echo "(Editing files in $APP_DIR will reload the app automatically.)"
echo "Log in at http://localhost:${HOST_PORT}/login with your own AWX username/password."
echo

RUN_PROXY_ARGS=()
if [ -n "$PROXY_URL" ]; then
  RUN_PROXY_ARGS+=(
    -e HTTP_PROXY="$PROXY_URL"
    -e HTTPS_PROXY="$PROXY_URL"
    -e http_proxy="$PROXY_URL"
    -e https_proxy="$PROXY_URL"
    -e NO_PROXY="$NO_PROXY_HOSTS"
    -e no_proxy="$NO_PROXY_HOSTS"
  )
fi

docker run --rm -it \
  --name "$CONTAINER_NAME" \
  -p "${HOST_PORT}:8080" \
  -v "${APP_DIR}:/app" \
  -e AWX_HOST="$AWX_HOST" \
  -e AWX_VERIFY_SSL="$AWX_VERIFY_SSL" \
  -e SECRET_KEY="$SECRET_KEY" \
  -e SESSION_COOKIE_SECURE=false \
  -e FLASK_DEBUG=1 \
  -e PORT=8080 \
  "${RUN_PROXY_ARGS[@]+"${RUN_PROXY_ARGS[@]}"}" \
  --entrypoint python3 \
  "$IMAGE_NAME" app.py
