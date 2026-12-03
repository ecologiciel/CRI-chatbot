#!/usr/bin/env bash
# Synthetic disposable Qdrant only; no host ports or production data.
set -Eeuo pipefail
root=$(git rev-parse --show-toplevel)
work=$(mktemp -d /tmp/evaluation-snapshot.XXXXXXXX)
case "$work" in /tmp/evaluation-snapshot.*) ;; *) exit 1;; esac
net="evaluation-snapshot-${work##*.}"
server="$net-qdrant"
postgres="$net-postgres"
image=${FIXTURE_API_IMAGE:?fixture image required}
[[ "$image" == chatbot-audit:contact-proxy-* ]]
docker image inspect "$image" qdrant/qdrant:v1.12.1 postgres:16-alpine >/dev/null
if docker network inspect "$net" >/dev/null 2>&1 || docker inspect "$server" >/dev/null 2>&1 || docker inspect "$postgres" >/dev/null 2>&1; then
  rmdir "$work"
  exit 1
fi
docker network create --internal "$net" >/dev/null
cleanup() {
  rc=$?
  if ((rc)); then docker logs --tail 15 "$server" 2>&1 || true; docker logs --tail 15 "$postgres" 2>&1 || true; fi
  docker rm -fv "$server" "$postgres" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
  rmdir "$work"
}
trap cleanup EXIT
docker run -d --name "$server" --network "$net" --network-alias fixture-qdrant \
  qdrant/qdrant:v1.12.1 >/dev/null
docker run -d --name "$postgres" --network "$net" --network-alias fixture-postgres \
  --tmpfs /var/lib/postgresql/data -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture \
  -e POSTGRES_DB=snapshot_fixture postgres:16-alpine >/dev/null
docker run --rm --network "$net" --no-healthcheck \
  -e TEST_SNAPSHOT_QDRANT=1 -e TEST_SNAPSHOT_DATABASE=1 -e PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  -e POSTGRES_PASSWORD=fixture -e REDIS_PASSWORD=fixture -e MINIO_ROOT_PASSWORD=fixture \
  -v "$root/backend/tests:/app/tests:ro" \
  -v "$root/scripts/analysis:/fixture-analysis:ro" \
  -v "$root/backend/app/services/rag/evaluation_context_snapshot.py:/app/app/services/rag/evaluation_context_snapshot.py:ro" \
  -v "$root/backend/app/services/rag/guarded_evaluation_runner.py:/app/app/services/rag/guarded_evaluation_runner.py:ro" \
  -v "$root/backend/app/services/rag/guarded_web_evaluation.py:/app/app/services/rag/guarded_web_evaluation.py:ro" \
  -v "$root/backend/app/core/evaluation_telemetry.py:/app/app/core/evaluation_telemetry.py:ro" \
  -v "$root/backend/app/scripts/guarded_onssa_web_evaluation.py:/app/app/scripts/guarded_onssa_web_evaluation.py:ro" \
  --entrypoint python "$image" -m pytest --noconftest -q \
  /app/tests/test_evaluation_context_snapshot_unit.py /app/tests/test_guarded_evaluation_runner.py \
  /app/tests/test_guarded_web_evaluation.py /app/tests/test_guarded_onssa_web_evaluation.py \
  /app/tests/test_evaluation_telemetry.py \
  /fixture-analysis/test_compare_guarded_evaluations.py
echo EVALUATION_SNAPSHOT_QDRANT_FIXTURE_OK
