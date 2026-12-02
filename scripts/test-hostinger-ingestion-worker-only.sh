#!/usr/bin/env bash
# All containers, tags and files here are synthetic and disposable.
set -Eeuo pipefail
root=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
fixture=$(mktemp -d /tmp/codex-purge-release.XXXXXXXX)
suffix=$(basename "$fixture" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')
project="test${suffix}"
old="purgetest-${suffix}:old"; candidate="purgetest-${suffix}:new"
bad="purgetest-${suffix}:bad"; tag="purgetest-${suffix}:worker"
cleanup() {
  rc=$?
  if (( rc != 0 )); then cat "$fixture/success.log" "$fixture/failure.log" 2>/dev/null || true; fi
  if [[ "$project" =~ ^testcodexpurgerelease[a-z0-9]+$ && -f "$fixture/deploy/docker-compose.hostinger.yml" ]]; then
    docker compose -p "$project" --env-file "$fixture/deploy/.env.demo" -f "$fixture/deploy/docker-compose.hostinger.yml" -f "$fixture/deploy/docker-compose.hostinger.local.yml" down -v --remove-orphans >/dev/null 2>&1 || rc=1
    for file in "$fixture"/backups/ingestion-worker-release.*/worker.rollback-tag; do
      if [[ -f "$file" ]]; then
        read -r rollback_tag < "$file"
        [[ "$rollback_tag" =~ ^chatbot-ingestion:rollback-[a-zA-Z0-9]{8}$ ]] || { rc=1; continue; }
        docker image rm "$rollback_tag" >/dev/null 2>&1 || true
      fi
    done
    for file in "$fixture"/backups/ingestion-worker-release.*/worker.original-tag; do
      if [[ -f "$file" ]]; then
        read -r original_tag < "$file"
        [[ "$original_tag" =~ ^chatbot-ingestion:original-[a-zA-Z0-9]{8}$ ]] || { rc=1; continue; }
        docker image rm "$original_tag" >/dev/null 2>&1 || true
      fi
    done
    for file in "$fixture"/backups/ingestion-stage.*/worker.original-tag "$fixture"/backups/ingestion-stage.*/worker.fallback-tag; do
      if [[ -f "$file" ]]; then
        read -r stage_tag < "$file"
        [[ "$stage_tag" =~ ^chatbot-ingestion:stage-(original|fallback)-[a-zA-Z0-9]{8}$ ]] || { rc=1; continue; }
        docker image rm "$stage_tag" >/dev/null 2>&1 || true
      fi
    done
  else rc=1; fi
  docker image rm "$old" "$candidate" "$bad" "$tag" >/dev/null 2>&1 || true
  case "$fixture" in /tmp/codex-purge-release.*) rm -rf -- "$fixture" ;; *) rc=1 ;; esac
  exit "$rc"
}
trap cleanup EXIT
mkdir -p "$fixture/deploy/scripts/backup" "$fixture/backups" "$fixture/image"
printf '%s\n' 'FROM redis:7-alpine' 'LABEL fixture=old' 'HEALTHCHECK --interval=1s --timeout=1s --retries=3 CMD false' 'ENTRYPOINT ["sh", "-c", "echo worker_started; exec sleep 600"]' > "$fixture/image/Dockerfile"
docker build -q -t "$old" "$fixture/image" >/dev/null
printf '%s\n' 'FROM redis:7-alpine' 'LABEL fixture=new' 'HEALTHCHECK --interval=1s --timeout=1s --retries=3 CMD test -f /tmp/worker-ready' 'ENTRYPOINT ["sh", "-c", "touch /tmp/worker-ready; echo worker_started; exec sleep 600"]' > "$fixture/image/Dockerfile"
docker build -q -t "$candidate" "$fixture/image" >/dev/null
printf '%s\n' 'FROM redis:7-alpine' 'LABEL fixture=bad' 'HEALTHCHECK --interval=1s --timeout=1s --retries=3 CMD test -f /tmp/worker-ready' 'ENTRYPOINT ["sh", "-c", "echo worker_started; exec sleep 600"]' > "$fixture/image/Dockerfile"
docker build -q -t "$bad" "$fixture/image" >/dev/null
docker tag "$old" "$tag"
cat > "$fixture/deploy/docker-compose.hostinger.yml" <<EOF
services:
  backend:
    image: redis:7-alpine
    entrypoint: ["sh", "-c", "exec sleep 600"]
    healthcheck: {test: ["CMD", "true"], interval: 1s, timeout: 1s, retries: 10}
  ingestion-worker: {image: $tag}
  agent-reply-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  purge-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  learning-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  whatsapp-inbox-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  whatsapp-relay: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  dossier-import-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  dossier-outbox-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
EOF
printf 'services:\n  ingestion-worker:\n    healthcheck:\n      test: ["NONE"]\n' > "$fixture/deploy/docker-compose.hostinger.local.yml"
printf 'FIXTURE=1\n' > "$fixture/deploy/.env.demo"
printf '#!/bin/sh\nexit 0\n' > "$fixture/deploy/scripts/backup/check-hostinger-backup.sh"
cd "$fixture/deploy"
git init -q
git -c user.name=Fixture -c user.email=fixture@example.invalid add docker-compose.hostinger.yml docker-compose.hostinger.local.yml scripts/backup/check-hostinger-backup.sh
git -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm fixture
export DEPLOY_DIR="$fixture/deploy" BACKUP_DIR="$fixture/backups" COMPOSE_PROJECT_NAME="$project" EXPECTED_HEAD="$(git rev-parse HEAD)"
c=(docker compose -p "$project" --env-file .env.demo -f docker-compose.hostinger.yml -f docker-compose.hostinger.local.yml)
"${c[@]}" up -d --wait --wait-timeout 30 >/dev/null
stage_worker() {
  local output
  output=$(bash "$root/stage-ingestion-rollback-image.sh")
  STAGED_BUNDLE=${output##*Ingestion rollback image staged: }
  [[ "$STAGED_BUNDLE" =~ ^/tmp/codex-purge-release\.[a-zA-Z0-9]{8}/backups/ingestion-stage\.[a-zA-Z0-9]{8}$ ]]
  export STAGED_BUNDLE
}
stage_worker
install_candidate_healthcheck() {
  printf 'services: {}\n' > "$fixture/deploy/docker-compose.hostinger.local.yml"
  git add docker-compose.hostinger.local.yml
  git -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm 'fixture heartbeat'
  export EXPECTED_HEAD="$(git rev-parse HEAD)"
}
install_candidate_healthcheck
# A Compose recreation between the configuration switch and deployment must
# use the staged, healthcheck-free image, not the original API probe.
"${c[@]}" up -d --no-deps --no-build --force-recreate ingestion-worker >/dev/null
[[ "$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$("${c[@]}" ps -q ingestion-worker)")" == none ]]
for service in backend agent-reply-worker purge-worker learning-worker whatsapp-inbox-worker whatsapp-relay dossier-import-worker dossier-outbox-worker; do "${c[@]}" ps -q "$service"; done > "$fixture/before"
CANDIDATE_WORKER="$candidate" bash "$root/deploy-hostinger-ingestion-worker-only.sh" > "$fixture/success.log" 2>&1
[[ $(docker inspect -f '{{.Image}}' "$("${c[@]}" ps -q ingestion-worker)") == "$(docker image inspect -f '{{.Id}}' "$candidate")" ]]
for service in backend agent-reply-worker purge-worker learning-worker whatsapp-inbox-worker whatsapp-relay dossier-import-worker dossier-outbox-worker; do "${c[@]}" ps -q "$service"; done > "$fixture/after"
cmp "$fixture/before" "$fixture/after"
# Recreate the pre-upgrade state: the original image's probe is disabled by
# the old Compose config, while candidate/rollback images own their probes.
printf 'services:\n  ingestion-worker:\n    healthcheck:\n      test: ["NONE"]\n' > "$fixture/deploy/docker-compose.hostinger.local.yml"
docker tag "$old" "$tag"
"${c[@]}" up -d --no-deps --no-build --force-recreate ingestion-worker >/dev/null
[[ "$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$("${c[@]}" ps -q ingestion-worker)")" == none ]]
git add docker-compose.hostinger.local.yml
git -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm 'fixture reset'
export EXPECTED_HEAD="$(git rev-parse HEAD)"
stage_worker
install_candidate_healthcheck
if CANDIDATE_WORKER="$bad" bash "$root/deploy-hostinger-ingestion-worker-only.sh" > "$fixture/failure.log" 2>&1; then
  echo 'Expected the invalid candidate to fail' >&2; exit 1
fi
grep -q 'Previous ingestion worker restored' "$fixture/failure.log"
grep -q 'Ingestion worker heartbeat unavailable' "$fixture/failure.log"
rollback_id=$(docker inspect -f '{{.Image}}' "$("${c[@]}" ps -q ingestion-worker)")
[[ "$(docker image inspect -f '{{json .RootFS.Layers}}' "$rollback_id")" == "$(docker image inspect -f '{{json .RootFS.Layers}}' "$old")" ]]
[[ "$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$("${c[@]}" ps -q ingestion-worker)")" == none ]]
"${c[@]}" up -d --no-deps --no-build --force-recreate ingestion-worker >/dev/null
[[ "$(docker inspect -f '{{.Image}}' "$("${c[@]}" ps -q ingestion-worker)")" == "$rollback_id" ]]
[[ "$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$("${c[@]}" ps -q ingestion-worker)")" == none ]]
echo INGESTION_WORKER_RELEASE_AND_ROLLBACK_OK
