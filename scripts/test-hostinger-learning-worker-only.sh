#!/usr/bin/env bash
# All containers, tags and files here are synthetic and disposable.
set -Eeuo pipefail
root=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
fixture=$(mktemp -d /tmp/codex-purge-release.XXXXXXXX)
suffix=$(basename "$fixture" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')
project="test${suffix}"
old="purgetest-${suffix}:old"; candidate="purgetest-${suffix}:new"
bad="purgetest-${suffix}:bad"; tag="purgetest-${suffix}:worker"
reconstructed="purgetest-${suffix}:reconstructed"
cleanup() {
  rc=$?
  if (( rc != 0 )); then cat "$fixture/success.log" "$fixture/failure.log" "$fixture/reconstructed.log" 2>/dev/null || true; fi
  if [[ "$project" =~ ^testcodexpurgerelease[a-z0-9]+$ && -f "$fixture/deploy/docker-compose.hostinger.yml" ]]; then
    docker compose -p "$project" --env-file "$fixture/deploy/.env.demo" -f "$fixture/deploy/docker-compose.hostinger.yml" -f "$fixture/deploy/docker-compose.hostinger.local.yml" down -v --remove-orphans >/dev/null 2>&1 || rc=1
    for file in "$fixture"/backups/learning-worker-release.*/worker.rollback-tag; do
      if [[ -f "$file" ]]; then
        read -r rollback_tag < "$file"
        [[ "$rollback_tag" =~ ^chatbot-learning:rollback-[a-zA-Z0-9]{8}$ ]] || { rc=1; continue; }
        docker image rm "$rollback_tag" >/dev/null 2>&1 || true
      fi
    done
  else rc=1; fi
  docker image rm "$old" "$candidate" "$bad" "$tag" "$reconstructed" >/dev/null 2>&1 || true
  case "$fixture" in /tmp/codex-purge-release.*) rm -rf -- "$fixture" ;; *) rc=1 ;; esac
  exit "$rc"
}
trap cleanup EXIT
mkdir -p "$fixture/deploy/scripts/backup" "$fixture/backups" "$fixture/image"
printf '%s\n' 'FROM redis:7-alpine' 'LABEL fixture=old' 'ENTRYPOINT ["sh", "-c", "echo learning_worker_started; exec sleep 600"]' > "$fixture/image/Dockerfile"
docker build -q -t "$old" "$fixture/image" >/dev/null
printf '%s\n' 'FROM redis:7-alpine' "LABEL fixture=new-$suffix" 'ENTRYPOINT ["sh", "-c", "echo learning_worker_started; exec sleep 600"]' > "$fixture/image/Dockerfile"
docker build -q -t "$candidate" "$fixture/image" >/dev/null
printf '%s\n' 'FROM redis:7-alpine' 'LABEL fixture=bad' 'ENTRYPOINT ["sh", "-c", "exit 1"]' > "$fixture/image/Dockerfile"
docker build -q -t "$bad" "$fixture/image" >/dev/null
docker tag "$old" "$tag"
cat > "$fixture/deploy/docker-compose.hostinger.yml" <<EOF
services:
  backend:
    image: redis:7-alpine
    entrypoint: ["sh", "-c", "exec sleep 600"]
    healthcheck: {test: ["CMD", "true"], interval: 1s, timeout: 1s, retries: 10}
  learning-worker: {image: $tag}
  agent-reply-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  purge-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  ingestion-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  whatsapp-inbox-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  whatsapp-relay: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  dossier-import-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
  dossier-outbox-worker: {image: redis:7-alpine, entrypoint: ["sleep", "600"]}
EOF
printf 'services: {}\n' > "$fixture/deploy/docker-compose.hostinger.local.yml"
printf 'FIXTURE=1\n' > "$fixture/deploy/.env.demo"
printf '#!/bin/sh\nexit 0\n' > "$fixture/deploy/scripts/backup/check-hostinger-backup.sh"
cd "$fixture/deploy"
git init -q
git -c user.name=Fixture -c user.email=fixture@example.invalid add docker-compose.hostinger.yml docker-compose.hostinger.local.yml scripts/backup/check-hostinger-backup.sh
git -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm fixture
export DEPLOY_DIR="$fixture/deploy" BACKUP_DIR="$fixture/backups" COMPOSE_PROJECT_NAME="$project" EXPECTED_HEAD="$(git rev-parse HEAD)"
c=(docker compose -p "$project" --env-file .env.demo -f docker-compose.hostinger.yml -f docker-compose.hostinger.local.yml)
"${c[@]}" up -d --wait --wait-timeout 30 >/dev/null
for service in backend agent-reply-worker purge-worker ingestion-worker whatsapp-inbox-worker whatsapp-relay dossier-import-worker dossier-outbox-worker; do "${c[@]}" ps -q "$service"; done > "$fixture/before"
CANDIDATE_WORKER="$candidate" bash "$root/deploy-hostinger-learning-worker-only.sh" > "$fixture/success.log" 2>&1
[[ $(docker inspect -f '{{.Image}}' "$("${c[@]}" ps -q learning-worker)") == "$(docker image inspect -f '{{.Id}}' "$candidate")" ]]
for service in backend agent-reply-worker purge-worker ingestion-worker whatsapp-inbox-worker whatsapp-relay dossier-import-worker dossier-outbox-worker; do "${c[@]}" ps -q "$service"; done > "$fixture/after"
cmp "$fixture/before" "$fixture/after"
if CANDIDATE_WORKER="$bad" bash "$root/deploy-hostinger-learning-worker-only.sh" > "$fixture/failure.log" 2>&1; then
  echo 'Expected the invalid candidate to fail' >&2; exit 1
fi
grep -q 'Previous learning worker restored' "$fixture/failure.log"
[[ $(docker inspect -f '{{.Image}}' "$("${c[@]}" ps -q learning-worker)") == "$(docker image inspect -f '{{.Id}}' "$candidate")" ]]

# Exercise the reconstructed rollback branch with a synthetic verifier. The
# real verifier is separately exercised against the reconstructed worker.
running=$("${c[@]}" ps -q learning-worker)
missing_image=$(docker inspect -f '{{.Image}}' "$running")
docker export "$running" | docker import --change 'ENTRYPOINT ["sh","-c","echo learning_worker_started; exec sleep 600"]' - "$reconstructed" >/dev/null
fallback=$(docker image inspect -f '{{.Id}}' "$reconstructed")
printf '#!/bin/sh\nexit 0\n' > "$fixture/deploy/scripts/verify-learning-recovery-image.sh"
docker image rm "$tag" >/dev/null
printf '%s\n' 'FROM redis:7-alpine' "LABEL codex.baseline=$fallback" 'ENTRYPOINT ["sh", "-c", "exit 1"]' > "$fixture/image/Dockerfile"
docker build -q -t "$bad" "$fixture/image" >/dev/null
# Docker normally refuses to remove an image used by a running container.
# Simulate this exceptional observation only for the exact inspect call.
mkdir -p "$fixture/bin"
real_docker=$(command -v docker)
cat > "$fixture/bin/docker" <<'EOF'
#!/usr/bin/env bash
if [[ ${1:-} == image && ${2:-} == inspect && ${3:-} == "${FIXTURE_MISSING_IMAGE:-}" && $# == 3 ]]; then exit 1; fi
exec "$FIXTURE_REAL_DOCKER" "$@"
EOF
chmod +x "$fixture/bin/docker"
if PATH="$fixture/bin:$PATH" FIXTURE_REAL_DOCKER="$real_docker" FIXTURE_MISSING_IMAGE="$missing_image" EXPECTED_RUNNING_IMAGE="$missing_image" RECONSTRUCTED_ROLLBACK="$reconstructed" CANDIDATE_WORKER="$bad" bash "$root/deploy-hostinger-learning-worker-only.sh" > "$fixture/reconstructed.log" 2>&1; then
  echo 'Expected invalid candidate with reconstructed rollback to fail' >&2; exit 1
fi
grep -q 'Reconstructed learning worker started' "$fixture/reconstructed.log"
[[ $(docker inspect -f '{{.Image}}' "$("${c[@]}" ps -q learning-worker)") == "$fallback" ]]
grep -q rolled_back_reconstructed "$fixture"/backups/learning-worker-release.*/state
echo LEARNING_WORKER_RELEASE_AND_ROLLBACK_OK
