#!/usr/bin/env bash
# Docker-only rehearsal; destructive operations are restricted to generated fixtures.
set -Eeuo pipefail
: "${TEST_OLD_BACKEND:?}" "${TEST_CANDIDATE:?}" "${TEST_SCHEMA_SOURCE:?}"
root=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
fixture=$(mktemp -d /tmp/codex-dossier-mode.XXXXXXXX)
suffix=$(basename "$fixture" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')
project="dossierfixture${suffix}"
api="${project}:api"; importer="${project}:import"; outbox="${project}:outbox"
[[ "$project" =~ ^dossierfixturecodexdossiermode[a-z0-9]+$ ]]
c=(docker compose -p "$project" --env-file "$fixture/deploy/.env.demo" -f "$fixture/deploy/docker-compose.hostinger.yml" -f "$fixture/deploy/docker-compose.hostinger.local.yml" --profile dossier-import --profile dossier-outbox)
cleanup(){
  rc=$?; trap - EXIT
  if (( rc != 0 )); then
    cat "$fixture"/*.log 2>/dev/null || true
    echo "FIXTURE_STATE: $(cat "$fixture/deploy/.dossier-cutover/state" 2>/dev/null || true)"
    sed -n '/^NOTIFICATION_OUTBOX_ENABLED=/p; /^DOSSIER_DURABLE_IMPORT_ENABLED=/p' "$fixture/deploy/.env.demo" 2>/dev/null || true
    "${c[@]}" exec -T backend python -c 'from app.core.config import get_settings; s=get_settings(); print("FIXTURE_FLAGS",s.notification_outbox_enabled,s.dossier_durable_import_enabled,s.whatsapp_config_require_encryption,s.agent_reply_outbox_enabled,s.whatsapp_durable_inbox_enabled,s.whatsapp_tenant_webhook_enabled)' 2>/dev/null || true
    "${c[@]}" config --format json | python3 -c 'import json,sys; x=json.load(sys.stdin); print("FIXTURE_COMPOSE_FLAGS",*[x["services"]["backend"]["environment"].get(k) for k in ("NOTIFICATION_OUTBOX_ENABLED","DOSSIER_DURABLE_IMPORT_ENABLED")])' || true
    env | grep -E '^(NOTIFICATION_OUTBOX_ENABLED|DOSSIER_DURABLE_IMPORT_ENABLED)=' || true
    "${c[@]}" logs --tail=8 dossier-import-worker dossier-outbox-worker 2>/dev/null || true
  fi
  if [[ "$fixture" =~ ^/tmp/codex-dossier-mode\.[a-zA-Z0-9]{8}$ && "$project" =~ ^dossierfixturecodexdossiermode[a-z0-9]+$ ]]; then
    docker rm -f "${project}-unexpected" >/dev/null 2>&1 || true
    "${c[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
    for tagfile in "$fixture"/deploy/.dossier-cutover/rollback-tag; do
      if [[ -f "$tagfile" ]]; then read -r tag < "$tagfile"; [[ "$tag" =~ ^chatbot-demo-api:dossier-cutover-[0-9]+-[0-9]+$ ]] && docker image rm "$tag" >/dev/null 2>&1 || true; fi
    done
    docker image rm "$api" "$importer" "$outbox" >/dev/null 2>&1 || true
    rm -rf -- "$fixture"
  else echo 'Unsafe fixture identity; cleanup refused' >&2; rc=1; fi
  exit "$rc"
}
trap cleanup EXIT
mkdir -p "$fixture/deploy/scripts/backup" "$fixture/deploy/backend/app/scripts" "$fixture/backups"
cp "$root/../backend/app/scripts/validate_cutover_containers.py" "$fixture/deploy/backend/app/scripts/"
printf '#!/bin/sh\n[ ! -e "$DEPLOY_DIR/fixture-backup-expired" ]\n' > "$fixture/deploy/scripts/backup/check-hostinger-backup.sh"
docker tag "$TEST_OLD_BACKEND" "$api"
cat > "$fixture/deploy/.env.demo" <<'EOF'
ENVIRONMENT=development
POSTGRES_DB=ragtest_release
POSTGRES_USER=fixture
POSTGRES_PASSWORD=fixture-pass
REDIS_PASSWORD=fixture-pass
MINIO_ROOT_USER=fixtureuser
MINIO_ROOT_PASSWORD=fixture-pass
KMS_MASTER_KEY=0707070707070707070707070707070707070707070707070707070707070707
WHATSAPP_CONFIG_REQUIRE_ENCRYPTION=true
WHATSAPP_DURABLE_INBOX_ENABLED=true
WHATSAPP_TENANT_WEBHOOK_ENABLED=true
AGENT_REPLY_OUTBOX_ENABLED=true
EOF
cat > "$fixture/deploy/docker-compose.hostinger.yml" <<EOF
x-env: &env
  ENVIRONMENT: development
  POSTGRES_HOST: postgres
  POSTGRES_DB: ragtest_release
  POSTGRES_USER: fixture
  POSTGRES_PASSWORD: fixture-pass
  REDIS_HOST: redis
  REDIS_PASSWORD: fixture-pass
  QDRANT_HOST: qdrant
  MINIO_ENDPOINT: minio:9000
  MINIO_ROOT_USER: fixtureuser
  MINIO_ROOT_PASSWORD: fixture-pass
  KMS_MASTER_KEY: '0707070707070707070707070707070707070707070707070707070707070707'
  WHATSAPP_CONFIG_REQUIRE_ENCRYPTION: 'true'
  WHATSAPP_DURABLE_INBOX_ENABLED: 'true'
  WHATSAPP_TENANT_WEBHOOK_ENABLED: 'true'
  AGENT_REPLY_OUTBOX_ENABLED: 'true'
  NOTIFICATION_OUTBOX_ENABLED: '\${NOTIFICATION_OUTBOX_ENABLED:-false}'
  DOSSIER_DURABLE_IMPORT_ENABLED: '\${DOSSIER_DURABLE_IMPORT_ENABLED:-false}'
services:
  postgres:
    image: postgres:16-alpine
    environment: {POSTGRES_USER: fixture, POSTGRES_PASSWORD: fixture-pass, POSTGRES_DB: ragtest_release}
    networks: [data]
  redis:
    image: redis:7-alpine
    command: redis-server --requirepass fixture-pass
    networks: [data]
  qdrant: {image: qdrant/qdrant:v1.12.1, networks: [data]}
  minio:
    image: dappros/minio:RELEASE.2025-09-07T16-13-09Z
    command: server /data
    environment: {MINIO_ROOT_USER: fixtureuser, MINIO_ROOT_PASSWORD: fixture-pass}
    networks: [data]
  backend:
    image: $api
    environment: *env
    command: uvicorn app.main:app --host 0.0.0.0 --port 8000
    healthcheck: {test: ["CMD", "python3.12", "-m", "app.scripts.healthcheck"], interval: 2s, timeout: 3s, retries: 30}
    networks: [data]
  dossier-import-worker:
    image: $importer
    profiles: [dossier-import]
    environment: {<<: *env, RUNTIME_ROLE: dossier_import}
    command: arq app.workers.import_dossier.WorkerSettings
    networks: [data]
  dossier-outbox-worker:
    image: $outbox
    profiles: [dossier-outbox]
    environment: {<<: *env, RUNTIME_ROLE: dossier_outbox}
    command: arq app.workers.notification_outbox.WorkerSettings
    networks: [data]
networks:
  data: {internal: true}
EOF
printf 'services: {}\n' > "$fixture/deploy/docker-compose.hostinger.local.yml"
cd "$fixture/deploy"
git init -q; git config user.email fixture@example.invalid; git config user.name Fixture
git add docker-compose.hostinger.yml docker-compose.hostinger.local.yml scripts/backup/check-hostinger-backup.sh backend/app/scripts/validate_cutover_containers.py
git commit -qm fixture
export DEPLOY_DIR="$fixture/deploy" BACKUP_DIR="$fixture/backups" COMPOSE_PROJECT_NAME="$project"
export EXPECTED_HEAD="$(git rev-parse HEAD)" CANDIDATE_API="$TEST_CANDIDATE"
"${c[@]}" up -d postgres redis qdrant minio >/dev/null
ready=0
for i in $(seq 1 60); do if "${c[@]}" exec -T postgres psql -U fixture -d ragtest_release -Atqc 'SELECT 1' >/dev/null 2>&1; then ready=1; break; fi; sleep 1; done
[[ "$ready" == 1 ]]
docker exec "$TEST_SCHEMA_SOURCE" sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --schema-only --no-owner --no-acl' | "${c[@]}" exec -T postgres psql -U fixture -d ragtest_release -v ON_ERROR_STOP=1 -q >/dev/null
"${c[@]}" exec -T postgres psql -U fixture -d ragtest_release -v ON_ERROR_STOP=1 -q -c "INSERT INTO public.alembic_version VALUES ('0019g_mapping')"
"${c[@]}" up -d --wait --wait-timeout 120 backend >/dev/null
# A legacy queue item must prevent flag activation; pre-commit recovery restores the API.
"${c[@]}" exec -T redis redis-cli -a fixture-pass zadd arq:queue:dossier-import 1 fixture-job >/dev/null 2>&1
if bash "$root/enable-hostinger-dossier-durable.sh" > "$fixture/block.log" 2>&1; then echo 'Expected legacy backlog refusal' >&2; exit 1; fi
[[ "$(cat .dossier-cutover/state)" == stopping ]]
! grep -q '^DOSSIER_DURABLE_IMPORT_ENABLED=' .env.demo
bash "$root/enable-hostinger-dossier-durable.sh" --recover > "$fixture/recover-old.log" 2>&1
[[ "$(cat .dossier-cutover/state)" == rolled_back ]]
"${c[@]}" exec -T backend python -m app.scripts.healthcheck
"${c[@]}" exec -T redis redis-cli -a fixture-pass zrem arq:queue:dossier-import fixture-job >/dev/null 2>&1
echo DOSSIER_PRECOMMIT_RECOVERY_OK
read -r rollback_tag < .dossier-cutover/rollback-tag
docker image rm "$rollback_tag" >/dev/null
rm -rf -- .dossier-cutover
# Interrupt at the durable commit marker, then resume forward only.
bash "$root/enable-hostinger-dossier-durable.sh" > "$fixture/interrupted.log" 2>&1 & activate=$!
observed=0
for i in $(seq 1 400); do
  if [[ -f .dossier-cutover/state && "$(cat .dossier-cutover/state)" == committing ]]; then observed=1; kill -TERM "$activate" 2>/dev/null || true; break; fi
  if ! kill -0 "$activate" 2>/dev/null; then break; fi
  sleep 0.1
done
[[ "$observed" == 1 ]] || { echo 'Commit marker not observed' >&2; wait "$activate" || true; exit 1; }
wait "$activate" || true
# An interrupted shell can leave a Docker CLI child holding inherited locks.
# Recovery must wait for that child to finish; never run it concurrently.
locks_released=0
for i in $(seq 1 120); do
  if (flock -x -n 8 && flock -x -n 9) 8>"$DEPLOY_DIR/.kms-rotation.lock" 9>"$BACKUP_DIR/.cold-backup.lock"; then locks_released=1; break; fi
  sleep 1
done
[[ "$locks_released" == 1 ]] || { echo 'Interrupted child did not release locks' >&2; exit 1; }
[[ "$(cat .dossier-cutover/state)" == committing ]]
if COMPOSE_PROJECT_NAME="${project}wrong" bash "$root/enable-hostinger-dossier-durable.sh" --recover > "$fixture/recover-project.log" 2>&1; then echo 'Expected project mismatch refusal' >&2; exit 1; fi
[[ "$(cat .dossier-cutover/state)" == committing ]]
cp -p .env.demo "$fixture/env.interrupted"
touch fixture-backup-expired
printf '\nFIXTURE_EXTERNAL_CHANGE=1\n' >> .env.demo
if bash "$root/enable-hostinger-dossier-durable.sh" --recover > "$fixture/recover-modified.log" 2>&1; then echo 'Expected modified environment refusal' >&2; exit 1; fi
grep -q '^FIXTURE_EXTERNAL_CHANGE=1$' .env.demo
[[ "$(cat .dossier-cutover/state)" == committing ]]
cp -p "$fixture/env.interrupted" .env.demo
bash "$root/enable-hostinger-dossier-durable.sh" --recover > "$fixture/recover-forward.log" 2>&1
[[ "$(cat .dossier-cutover/state)" == completed ]]
rm -f fixture-backup-expired
grep -q '^NOTIFICATION_OUTBOX_ENABLED=true$' .env.demo
grep -q '^DOSSIER_DURABLE_IMPORT_ENABLED=true$' .env.demo
"${c[@]}" exec -T backend python -c 'from app.core.config import get_settings; s=get_settings(); assert s.notification_outbox_enabled and s.dossier_durable_import_enabled'
echo DOSSIER_POSTCOMMIT_FORWARD_RECOVERY_OK
# A crash after services started must not restart them or interrupt in-flight work.
for service in backend dossier-import-worker dossier-outbox-worker; do "${c[@]}" ps -q "$service"; done > "$fixture/before"
printf '%s\n' committing > .dossier-cutover/state
rogue="${project}-unexpected"
docker run -d --name "$rogue" --network "${project}_data" redis:7-alpine sleep 180 >/dev/null
if bash "$root/enable-hostinger-dossier-durable.sh" --recover > "$fixture/recover-rogue.log" 2>&1; then echo 'Expected unexpected-container refusal' >&2; exit 1; fi
[[ "$(cat .dossier-cutover/state)" == reconciliation_required ]]
docker rm -f "$rogue" >/dev/null
if bash "$root/enable-hostinger-dossier-durable.sh" --recover > "$fixture/recover-still-blocked.log" 2>&1; then echo 'Reconciliation must remain required' >&2; exit 1; fi
# This synthetic rogue never wrote data; the test can explicitly resolve it.
[[ "$("${c[@]}" exec -T postgres psql -U fixture -d ragtest_release -Atqc 'SELECT count(*) FROM public.dossier_import_requests')" == 0 ]]
printf '%s\n' committing > .dossier-cutover/state
bash "$root/enable-hostinger-dossier-durable.sh" --recover > "$fixture/recover-running.log" 2>&1
for service in backend dossier-import-worker dossier-outbox-worker; do "${c[@]}" ps -q "$service"; done > "$fixture/after"
cmp "$fixture/before" "$fixture/after"
[[ "$(cat .dossier-cutover/state)" == completed ]]
echo DOSSIER_RECOVERY_PRESERVES_RUNNING_SERVICES_OK
