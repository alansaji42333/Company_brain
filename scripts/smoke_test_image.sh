#!/bin/bash
# Start a built image and check that it really serves the app.
#
# Usage:  scripts/smoke_test_image.sh <image>
#
# Needs an empty Postgres with pgvector; by default the one on localhost:5432
# with user "postgres" and no password (override with SMOKE_DATABASE_URL).
set -euo pipefail

IMAGE="$1"
DB="${SMOKE_DATABASE_URL:-postgresql+asyncpg://postgres@localhost:5432/postgres}"
PORT="${SMOKE_PORT:-8000}"
NAME="company-brain-smoke"
URL="http://localhost:$PORT"

cleanup() {
    status=$?
    [ "$status" -eq 0 ] || docker logs "$NAME" 2>&1 | tail -40
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    exit "$status"
}
trap cleanup EXIT

docker run -d --name "$NAME" --network host \
    -e DATABASE_URL="$DB" -e PORT="$PORT" -e JWT_SECRET=smoke-test-only \
    -e OLLAMA_BASE_URL=http://localhost:1 -e OLLAMA_API_KEY=unused -e LLM_MODEL=unused \
    "$IMAGE" >/dev/null

for _ in $(seq 60); do
    curl -fs "$URL/health" >/dev/null 2>&1 && break
    sleep 1
done
echo "health:  $(curl -fsS "$URL/health")"

BUNDLE=$(curl -fsS "$URL/" | grep -o '/assets/[^"]*\.js')
curl -fsS -o /dev/null "$URL$BUNDLE"
echo "page:    $BUNDLE loads"
echo "OK"
