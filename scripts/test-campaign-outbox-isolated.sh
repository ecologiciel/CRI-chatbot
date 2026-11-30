#!/usr/bin/env bash
# Test against synthetic data only. Does not access the production database.
set -Eeuo pipefail
[[ -z "${DOCKER_HOST:-}" && -z "${DOCKER_CONTEXT:-}" ]]
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
work=$(mktemp -d /tmp/codex-campaign-test.XXXXXXXX)
suffix=${work##*.}; suffix=${suffix,,}
network="codexcampaign${suffix}"; postgres="${network}-pg"
base="${network}-base:local"; image="${network}-test:local"
cleanup() {
  docker rm -f "$postgres" >/dev/null 2>&1 || true
  docker network rm "$network" >/dev/null 2>&1 || true
  docker image rm "$image" "$base" >/dev/null 2>&1 || true
  rm -f -- "$work/Dockerfile"
  rmdir -- "$work"
}
trap cleanup EXIT
docker tag "$(docker inspect -f '{{.Image}}' chatbot-demo-backend-1)" "$base"
cat > "$work/Dockerfile" <<'DOCKER'
ARG BASE
FROM ${BASE}
USER root
RUN pip install --no-cache-dir pytest==8.3.4 pytest-asyncio==0.25.2
COPY backend/app/ /app/app/
COPY backend/alembic/ /app/alembic/
COPY backend/tests/ /app/tests/
DOCKER
docker build --build-arg "BASE=$base" -f "$work/Dockerfile" -t "$image" "$root"
docker network create --internal "$network" >/dev/null
docker run -d --name "$postgres" --network "$network" --network-alias fixture-postgres -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture-test -e POSTGRES_DB=ragtest_campaign postgres:16-alpine >/dev/null
ready=0
for i in $(seq 1 60); do
  if docker exec "$postgres" pg_isready -U fixture -d ragtest_campaign >/dev/null 2>&1; then ready=1; break; fi
  sleep 1
done
[[ "$ready" == 1 ]]
args=(--rm --network "$network" -e ENVIRONMENT=development -e POSTGRES_HOST=fixture-postgres -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture-test -e POSTGRES_DB=ragtest_campaign -e REDIS_PASSWORD=fixture -e MINIO_ROOT_PASSWORD=fixture -e TEST_CAMPAIGN_OUTBOX_DB_URL=postgresql+asyncpg://fixture:fixture-test@fixture-postgres:5432/ragtest_campaign)
docker run "${args[@]}" --entrypoint python "$image" -m alembic upgrade head
docker run "${args[@]}" --entrypoint python "$image" -m pytest -q -p no:cacheprovider tests/test_campaign_outbox_real_postgres.py
echo CAMPAIGN_FIXTURE_OK
