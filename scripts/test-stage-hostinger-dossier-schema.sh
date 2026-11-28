#!/usr/bin/env bash
# Real Docker rehearsal; only unique fixture resources are changed.
set -Eeuo pipefail
umask 077
: "${TEST_CANDIDATE:?Candidate image required}"
root=$(mktemp -d /tmp/codex-schema-test.XXXXXXXX)
suffix=${root##*.}; suffix=${suffix,,}
project="test_schema${suffix}"
c=(docker compose --project-name "$project" --env-file "$root/.env.demo" -f "$root/docker-compose.hostinger.yml" -f "$root/docker-compose.hostinger.local.yml")
cleanup() {
  result=$?
  trap - EXIT
  if [[ "$root" =~ ^/tmp/codex-schema-test\.[a-zA-Z0-9]{8}$ && "$project" =~ ^test_schema[a-z0-9]{8}$ ]]; then
    "${c[@]}" --profile dossier-import --profile dossier-outbox down --volumes --remove-orphans >/dev/null 2>&1 || result=1
    rm -rf -- "$root"
  else
    echo 'Invalid fixture path; cleanup refused' >&2
    result=1
  fi
  exit "$result"
}
trap cleanup EXIT
mkdir -p "$root/scripts/backup" "$root/backups"
cat > "$root/docker-compose.hostinger.yml" <<'YAML'
services:
  postgres:
    image: postgres:16-alpine
    environment: { POSTGRES_USER: fixture, POSTGRES_PASSWORD: fixture-test, POSTGRES_DB: ragtest_schema }
    healthcheck: { test: ["CMD-SHELL", "pg_isready -U fixture -d ragtest_schema"], interval: 2s, timeout: 2s, retries: 30 }
    networks: [fixture]
  backend:
    image: redis:7-alpine
    pull_policy: build
    build: { context: ., dockerfile: Dockerfile }
    entrypoint: ["sleep", "600"]
    environment:
      ENVIRONMENT: development
      POSTGRES_HOST: postgres
      POSTGRES_USER: fixture
      POSTGRES_PASSWORD: fixture-test
      POSTGRES_DB: ragtest_schema
      REDIS_PASSWORD: fixture-test
      MINIO_ROOT_PASSWORD: fixture-test
      NOTIFICATION_OUTBOX_ENABLED: ${NOTIFICATION_OUTBOX_ENABLED:-false}
      DOSSIER_DURABLE_IMPORT_ENABLED: ${DOSSIER_DURABLE_IMPORT_ENABLED:-false}
    healthcheck: { test: ["CMD", "true"], interval: 2s, timeout: 2s, retries: 10 }
    networks: [fixture]
  dossier-import-worker: { image: redis:7-alpine, entrypoint: ["sleep", "600"], profiles: ["dossier-import"], networks: [fixture] }
  dossier-outbox-worker: { image: redis:7-alpine, entrypoint: ["sleep", "600"], profiles: ["dossier-outbox"], networks: [fixture] }
networks:
  fixture: { internal: true }
YAML
if [[ "${TEST_FIXTURE_WITHOUT_PROFILES:-0}" == 1 ]]; then
  sed -i '/^  dossier-import-worker:/d; /^  dossier-outbox-worker:/d' "$root/docker-compose.hostinger.yml"
fi
printf 'services: {}\n' > "$root/docker-compose.hostinger.local.yml"
printf 'FIXTURE=true\n' > "$root/.env.demo"
printf '#!/usr/bin/env bash\nexit 0\n' > "$root/scripts/backup/check-hostinger-backup.sh"
cp "$(dirname "$0")/stage-hostinger-dossier-schema.sh" "$root/scripts/"
cd "$root"
git init -q
git -c user.name=Fixture -c user.email=fixture@example.invalid add scripts docker-compose.hostinger.yml docker-compose.hostinger.local.yml
git -c user.name=Fixture -c user.email=fixture@example.invalid -c commit.gpgsign=false commit -qm fixture
head=$(git rev-parse HEAD)
"${c[@]}" up -d --no-build --wait postgres backend >/dev/null
[[ "$TEST_CANDIDATE" =~ ^[a-z0-9][a-z0-9._/:\-]*$ ]] || exit 1
printf 'services:\n  backend:\n    image: %s\n' "$TEST_CANDIDATE" > "$root/candidate.yml"
"${c[@]}" -f "$root/candidate.yml" run --rm --no-deps --entrypoint python --pull never backend -m alembic upgrade 0019d_reply >/dev/null
api=$("${c[@]}" ps -q backend)
export DEPLOY_DIR="$root" BACKUP_DIR="$root/backups" COMPOSE_PROJECT_NAME="$project" EXPECTED_HEAD="$head"
if NOTIFICATION_OUTBOX_ENABLED=true CANDIDATE_BACKEND="$TEST_CANDIDATE" bash scripts/stage-hostinger-dossier-schema.sh; then
  echo 'Enabled feature must block migration' >&2; exit 1
fi
if CANDIDATE_BACKEND=redis:7-alpine bash scripts/stage-hostinger-dossier-schema.sh; then
  echo 'Invalid candidate must fail' >&2; exit 1
fi
[[ "$("${c[@]}" exec -T postgres psql -X -U fixture -d ragtest_schema -Atqc 'SELECT version_num FROM public.alembic_version')" == 0019d_reply ]]
[[ "$("${c[@]}" ps -q backend)" == "$api" ]]
CANDIDATE_BACKEND="$TEST_CANDIDATE" bash scripts/stage-hostinger-dossier-schema.sh
[[ "$("${c[@]}" exec -T postgres psql -X -U fixture -d ragtest_schema -Atqc 'SELECT version_num FROM public.alembic_version')" == 0019g_mapping ]]
[[ "$("${c[@]}" ps -q backend)" == "$api" && "$(docker inspect -f '{{.State.Health.Status}}' "$api")" == healthy ]]
if CANDIDATE_BACKEND="$TEST_CANDIDATE" bash scripts/stage-hostinger-dossier-schema.sh; then
  echo 'Unexpected existing revision must block reapplication' >&2; exit 1
fi
echo DOSSIER_SCHEMA_STAGE_TEST_OK
