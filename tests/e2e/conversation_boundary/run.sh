#!/usr/bin/env bash
# Real JWT/Redis/PostgreSQL, synthetic data only; no external network or sends.
set -Eeuo pipefail
root=$(git rev-parse --show-toplevel)
work=$(mktemp -d /tmp/conversation-boundary.XXXXXXXX)
case "$work" in /tmp/conversation-boundary.*) ;; *) exit 1;; esac
net="conversation-boundary-${work##*.}"
db="$net-db"; redis="$net-redis"
api_image=${FIXTURE_API_IMAGE:?fixture image required}
[[ "$api_image" == chatbot-audit:conversation-boundary-* ]] || exit 1
docker image inspect "$api_image" >/dev/null
if docker network inspect "$net" >/dev/null 2>&1 || docker inspect "$db" >/dev/null 2>&1 || docker inspect "$redis" >/dev/null 2>&1; then rmdir "$work"; exit 1; fi
docker network create --internal "$net" >/dev/null
cleanup() {
  rc=$?
  if ((rc)); then docker logs --tail 15 "$db" 2>&1 || true; docker logs --tail 15 "$redis" 2>&1 || true; fi
  docker rm -f "$db" "$redis" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
  rmdir "$work"
}
trap cleanup EXIT
docker run -d --name "$db" --network "$net" --network-alias fixture-db -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture-pass -e POSTGRES_DB=ragtest_conversation_boundary postgres:16-alpine >/dev/null
docker run -d --name "$redis" --network "$net" --network-alias fixture-redis redis:7-alpine redis-server --requirepass fixture-pass >/dev/null
ready=0
for i in $(seq 1 40); do if docker exec "$db" pg_isready -U fixture -d ragtest_conversation_boundary >/dev/null 2>&1; then ready=1; break; fi; sleep 1; done
[[ "$ready" == 1 ]]
common=(-e POSTGRES_HOST=fixture-db -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture-pass -e POSTGRES_DB=ragtest_conversation_boundary
  -e REDIS_HOST=fixture-redis -e REDIS_PASSWORD=fixture-pass -e MINIO_ROOT_USER=fixtureuser -e MINIO_ROOT_PASSWORD=fixture-pass
  -e JWT_SECRET_KEY=fixture-secret-at-least-32-characters-long -e KMS_MASTER_KEY=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  -e GEMINI_API_KEY=fixture-key -e PYTHONPATH=/app)
docker run --rm --network "$net" "${common[@]}" "$api_image" alembic upgrade head >/dev/null
docker run --rm --network "$net" "${common[@]}" \
  -e TEST_CONVERSATION_BOUNDARY_DB_URL=postgresql+asyncpg://fixture:fixture-pass@fixture-db:5432/ragtest_conversation_boundary \
  -e TEST_CONVERSATION_BOUNDARY_REDIS_URL=redis://:fixture-pass@fixture-redis:6379/0 \
  -v "$root/backend/tests:/app/tests:ro" -v "$root/backend/pyproject.toml:/app/pyproject.toml:ro" \
  --entrypoint python "$api_image" -m pytest -q -p no:cacheprovider tests/test_conversations_http_tenant_boundary.py
echo CONVERSATION_BOUNDARY_FIXTURE_OK
