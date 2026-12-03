#!/usr/bin/env bash
# Synthetic disposable Qdrant only; no host ports or production data.
set -Eeuo pipefail
root=$(git rev-parse --show-toplevel)
work=$(mktemp -d /tmp/evaluation-snapshot.XXXXXXXX)
case "$work" in /tmp/evaluation-snapshot.*) ;; *) exit 1;; esac
net="evaluation-snapshot-${work##*.}"
server="$net-qdrant"
image=${FIXTURE_API_IMAGE:?fixture image required}
[[ "$image" == chatbot-audit:contact-proxy-* ]]
docker image inspect "$image" qdrant/qdrant:v1.12.1 >/dev/null
if docker network inspect "$net" >/dev/null 2>&1 || docker inspect "$server" >/dev/null 2>&1; then
  rmdir "$work"
  exit 1
fi
docker network create --internal "$net" >/dev/null
cleanup() {
  rc=$?
  if ((rc)); then docker logs --tail 15 "$server" 2>&1 || true; fi
  docker rm -f "$server" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
  rmdir "$work"
}
trap cleanup EXIT
docker run -d --name "$server" --network "$net" --network-alias fixture-qdrant \
  qdrant/qdrant:v1.12.1 >/dev/null
docker run --rm --network "$net" --no-healthcheck \
  -e TEST_SNAPSHOT_QDRANT=1 -e PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  -v "$root/backend/tests:/app/tests:ro" \
  -v "$root/backend/app/services/rag/evaluation_context_snapshot.py:/app/app/services/rag/evaluation_context_snapshot.py:ro" \
  --entrypoint python "$image" -m pytest --noconftest -q /app/tests/test_evaluation_context_snapshot_unit.py
echo EVALUATION_SNAPSHOT_QDRANT_FIXTURE_OK
