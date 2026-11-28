#!/usr/bin/env bash
# Synthetic end-to-end test of a candidate image on an isolated local daemon.
set -Eeuo pipefail
[[ -z "${DOCKER_HOST:-}" && -z "${DOCKER_CONTEXT:-}" ]]
[[ "$(docker context inspect --format '{{.Endpoints.docker.Host}}')" == unix:///var/run/docker.sock ]]
candidate="${CANDIDATE_IMAGE:-codex-dossier-candidate:local}"
docker image inspect "$candidate" >/dev/null
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
work=$(mktemp -d "$root/codex-dossier-image.XXXXXXXX")
suffix=$(basename "$work" | tr -cd 'a-zA-Z0-9' | tr '[:upper:]' '[:lower:]')
project="fixture_${suffix}"
[[ "$project" =~ ^fixture_codexdossierimage[a-z0-9]+$ ]]
[[ -z "$(docker ps -aq --filter "label=com.docker.compose.project=$project")" ]]
[[ -z "$(docker volume ls -q --filter "label=com.docker.compose.project=$project")" ]]
[[ -z "$(docker network ls -q --filter "label=com.docker.compose.project=$project")" ]]
if docker network inspect "${project}_fixture" >/dev/null 2>&1; then
  echo 'Fixture network name already exists' >&2
  exit 1
fi
export TESTS_DIR="$root/backend/tests" CANDIDATE_IMAGE="$candidate"
compose=(docker compose --project-name "$project" -f "$work/compose.yml")
cleanup() {
  result=$?
  trap - EXIT
  if [[ "$project" =~ ^fixture_codexdossierimage[a-z0-9]+$ && "$work" == "$root"/codex-dossier-image.* ]]; then
    "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || result=1
    rm -f -- "$work/compose.yml"
    rmdir -- "$work" || result=1
  else
    echo 'Invalid fixture identity; cleanup refused' >&2
    result=1
  fi
  exit "$result"
}
trap cleanup EXIT
cat > "$work/compose.yml" <<'YAML'
services:
  fixture-postgres:
    image: postgres:16-alpine
    environment:
      POSTGRES_USER: fixture
      POSTGRES_PASSWORD: fixture-test
      POSTGRES_DB: ragtest_image_fixture
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U fixture -d ragtest_image_fixture"]
      interval: 2s
      timeout: 3s
      retries: 30
    networks: [fixture]
  fixture-redis:
    image: redis:7-alpine
    command: ["redis-server", "--requirepass", "fixture-redis-2026", "--save", "", "--appendonly", "no"]
    healthcheck:
      test: ["CMD-SHELL", "REDISCLI_AUTH=fixture-redis-2026 redis-cli ping | grep -q PONG"]
      interval: 2s
      timeout: 3s
      retries: 30
    networks: [fixture]
  fixture-minio:
    image: dappros/minio:RELEASE.2025-09-07T16-13-09Z
    command: server /data
    environment:
      MINIO_ROOT_USER: fixtureadmin
      MINIO_ROOT_PASSWORD: fixture-secret-2026
    networks: [fixture]
  app:
    image: ${CANDIDATE_IMAGE}
    environment:
      ENVIRONMENT: development
      POSTGRES_HOST: fixture-postgres
      POSTGRES_PORT: '5432'
      POSTGRES_USER: fixture
      POSTGRES_PASSWORD: fixture-test
      POSTGRES_DB: ragtest_image_fixture
      REDIS_HOST: fixture-redis
      REDIS_PORT: '6379'
      REDIS_PASSWORD: fixture-redis-2026
      MINIO_ENDPOINT: fixture-minio:9000
      MINIO_ROOT_USER: fixtureadmin
      MINIO_ROOT_PASSWORD: fixture-secret-2026
      TEST_NOTIFICATION_OUTBOX_DB_URL: postgresql+asyncpg://fixture:fixture-test@fixture-postgres:5432/ragtest_image_fixture
      TEST_IMPORT_S3_ENDPOINT: fixture-minio:9000
      TEST_IMPORT_ARQ: '1'
    volumes:
      - ${TESTS_DIR}:/app/tests:ro
    networks: [fixture]
networks:
  fixture:
    internal: true
YAML
"${compose[@]}" up -d --wait fixture-postgres fixture-redis fixture-minio
"${compose[@]}" run --rm --no-deps --entrypoint python app -m alembic upgrade head
if [[ "${TEST_IMPORT_BROAD:-0}" == 1 ]]; then
  "${compose[@]}" run --rm --no-deps --entrypoint python app -m pytest -q -p no:cacheprovider tests/test_notification_outbox_real_postgres.py
else
  "${compose[@]}" run --rm --no-deps --entrypoint python app -m pytest -q -p no:cacheprovider tests/test_notification_outbox_real_postgres.py::test_http_real_s3_and_database_import_path tests/test_notification_outbox_real_postgres.py::test_stale_upload_quarantine_and_retry_refresh tests/test_notification_outbox_real_postgres.py::test_durable_cutover_rejects_active_schedules
fi
echo 'ISOLATED_IMAGE_IMPORT_OK'
