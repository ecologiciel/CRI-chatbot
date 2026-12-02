#!/usr/bin/env bash
# Release a tested learning worker image while preserving every other service.
set -Eeuo pipefail
umask 077
DEPLOY_DIR=${DEPLOY_DIR:-/opt/chatbot-demo}
BACKUP_DIR=${BACKUP_DIR:-/root/chatbot-backups}
PROJECT=${COMPOSE_PROJECT_NAME:-chatbot-demo}
: "${EXPECTED_HEAD:?Expected source commit required}"
: "${CANDIDATE_WORKER:?Tested worker image required}"
[[ "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || exit 1
cd "$DEPLOY_DIR"
[[ -f .env.demo && ! -L .env.demo && -d "$BACKUP_DIR" && ! -L "$BACKUP_DIR" ]] || exit 1
[[ ! -L .kms-rotation.lock && ! -L .kms-maintenance && ! -e .kms-maintenance/journal && ! -L .kms-maintenance/journal ]] || exit 1
[[ ! -L "$BACKUP_DIR/.cold-backup.lock" && ! -e "$BACKUP_DIR/.cold-backup-services" && ! -L "$BACKUP_DIR/.cold-backup-services" ]] || exit 1
exec 8> .kms-rotation.lock; flock -x -n 8 || { echo 'KMS maintenance in progress' >&2; exit 1; }
# Refuse maintenance while a dossier cutover needs recovery. The shared
# maintenance lock is already held, so the journal cannot change concurrently.
if [[ -e "$DEPLOY_DIR/.dossier-cutover" || -L "$DEPLOY_DIR/.dossier-cutover" ]]; then
  [[ -d "$DEPLOY_DIR/.dossier-cutover" && ! -L "$DEPLOY_DIR/.dossier-cutover" && -f "$DEPLOY_DIR/.dossier-cutover/state" && ! -L "$DEPLOY_DIR/.dossier-cutover/state" ]] || { echo 'Unsafe dossier cutover journal' >&2; exit 1; }
  cutover_state=$(<"$DEPLOY_DIR/.dossier-cutover/state")
  [[ "$cutover_state" == completed || "$cutover_state" == rolled_back ]] || { echo 'Dossier cutover recovery required' >&2; exit 1; }
fi
exec 9> "$BACKUP_DIR/.cold-backup.lock"; flock -x -n 9 || { echo 'Backup in progress' >&2; exit 1; }
[[ "$(git rev-parse HEAD)" == "$EXPECTED_HEAD" && -z "$(git status --porcelain --untracked-files=no)" ]] || { echo 'Unexpected source tree' >&2; exit 1; }
BACKUP_DIR="$BACKUP_DIR" BACKUP_VERIFY_HASH=1 bash scripts/backup/check-hostinger-backup.sh
c=(docker compose --project-name "$PROJECT" --env-file .env.demo -f docker-compose.hostinger.yml -f docker-compose.hostinger.local.yml --profile whatsapp-durable --profile agent-replies --profile local-wa-relay --profile dossier-import --profile dossier-outbox)
tag=$("${c[@]}" config --no-interpolate --format json | python3 -c '
import json,re,sys
s=json.load(sys.stdin)["services"]; tag=s["learning-worker"]["image"]
if not re.fullmatch(r"[a-z0-9][a-z0-9._/:\-]*",tag): raise SystemExit("Invalid worker tag")
if any(item.get("image")==tag for name,item in s.items() if name!="learning-worker"): raise SystemExit("Worker tag is shared")
print(tag)')
mapfile -t worker_ids < <("${c[@]}" ps -q learning-worker)
[[ ${#worker_ids[@]} == 1 && "$(docker inspect -f '{{.State.Running}}' "${worker_ids[0]}")" == true ]] || { echo 'Expected exactly one running learning worker' >&2; exit 1; }
old=$(docker inspect -f '{{.Image}}' "${worker_ids[0]}")
candidate=$(docker image inspect -f '{{.Id}}' "$CANDIDATE_WORKER")
[[ "$old" =~ ^sha256:[a-f0-9]{64}$ && "$candidate" =~ ^sha256:[a-f0-9]{64}$ && "$old" != "$candidate" ]] || exit 1
rollback_source=$old
rollback_reconstructed=0
if ! docker image inspect "$old" >/dev/null 2>&1; then
  : "${RECONSTRUCTED_ROLLBACK:?Original image unavailable; tested reconstructed image required}"
  : "${EXPECTED_RUNNING_IMAGE:?Expected running image required}"
  [[ "$old" == "$EXPECTED_RUNNING_IMAGE" ]] || { echo 'Unexpected running image' >&2; exit 1; }
  rollback_source=$(docker image inspect -f '{{.Id}}' "$RECONSTRUCTED_ROLLBACK")
  candidate_base=$(docker image inspect -f '{{ index .Config.Labels "codex.baseline" }}' "$CANDIDATE_WORKER")
  [[ "$rollback_source" =~ ^sha256:[a-f0-9]{64}$ && "$candidate_base" == "$rollback_source" ]] || { echo 'Candidate baseline mismatch' >&2; exit 1; }
  bash scripts/verify-learning-recovery-image.sh "${worker_ids[0]}" "$RECONSTRUCTED_ROLLBACK"
  rollback_reconstructed=1
fi
if docker image inspect "$tag" >/dev/null 2>&1; then
  [[ "$(docker image inspect -f '{{.Id}}' "$tag")" == "$rollback_source" ]] || { echo 'Worker tag points to a different image' >&2; exit 1; }
fi
declare -A preserved
for service in backend agent-reply-worker purge-worker ingestion-worker whatsapp-inbox-worker whatsapp-relay dossier-import-worker dossier-outbox-worker; do
  id=$("${c[@]}" ps -q "$service")
  [[ -n "$id" && "$(docker inspect -f '{{.State.Running}}' "$id")" == true ]] || { echo "Unavailable: $service" >&2; exit 1; }
  preserved[$service]=$id
done
[[ "$(docker inspect -f '{{.State.Health.Status}}' "${preserved[backend]}")" == healthy ]] || exit 1
bundle=$(mktemp -d "$BACKUP_DIR/learning-worker-release.XXXXXXXX")
rollback_tag="chatbot-learning:rollback-${bundle##*.}"
if docker image inspect "$rollback_tag" >/dev/null 2>&1; then echo 'Rollback tag already exists' >&2; exit 1; fi
docker tag "$rollback_source" "$rollback_tag"
printf '%s\n' "$rollback_source" > "$bundle/worker.image"
printf '%s\n' "$old" > "$bundle/previous-container-image-id"
printf '%s\n' "$rollback_reconstructed" > "$bundle/rollback-reconstructed"
printf '%s\n' "$rollback_tag" > "$bundle/worker.rollback-tag"
printf '%s\n' prepared > "$bundle/state"
echo "Recovery bundle: $bundle"
changed=0
rollback(){
  local rc=$?; (( rc != 0 )) || rc=1
  trap - ERR INT TERM
  if (( changed )); then
    set +e
    docker tag "$rollback_source" "$tag" && "${c[@]}" up -d --no-deps --no-build --force-recreate learning-worker
    id=$("${c[@]}" ps -q learning-worker)
    restored_ready=0
    for attempt in $(seq 1 45); do
      [[ -n "$id" && "$(docker inspect -f '{{.State.Running}}' "$id" 2>/dev/null)" == true ]] || break
      if docker logs "$id" 2>&1 | grep -q learning_worker_started; then restored_ready=1; break; fi
      sleep 2
    done
    if [[ "$restored_ready" == 1 && "$(docker inspect -f '{{.Image}}' "$id")" == "$rollback_source" ]]; then
      if (( rollback_reconstructed )); then
        printf '%s\n' rolled_back_reconstructed > "$bundle/state"; echo "Reconstructed learning worker started: $bundle" >&2
      else
        printf '%s\n' rolled_back > "$bundle/state"; echo "Previous learning worker restored: $bundle" >&2
      fi
    else
      printf '%s\n' manual_recovery_required > "$bundle/state"; echo "Learning worker rollback needs attention: $bundle" >&2
    fi
  fi
  exit "$rc"
}
trap rollback ERR INT TERM
changed=1
docker tag "$candidate" "$tag"
printf '%s\n' starting_candidate > "$bundle/state"
"${c[@]}" up -d --no-deps --no-build --force-recreate learning-worker
id=$("${c[@]}" ps -q learning-worker)
[[ -n "$id" && "$(docker inspect -f '{{.State.Running}}' "$id")" == true && "$(docker inspect -f '{{.Image}}' "$id")" == "$candidate" ]] || { echo 'Unexpected learning worker' >&2; false; }
# A running container alone does not prove that ARQ completed startup.
ready=0
for attempt in $(seq 1 45); do
  [[ "$(docker inspect -f '{{.State.Running}}' "$id" 2>/dev/null)" == true ]] || break
  output=$(docker logs "$id" 2>&1) || output=""
  if [[ "$output" == *learning_worker_started* ]]; then ready=1; break; fi
  sleep 2
done
[[ "$ready" == 1 ]] || { echo 'Learning worker startup marker unavailable' >&2; false; }
for service in "${!preserved[@]}"; do
  [[ "$("${c[@]}" ps -q "$service")" == "${preserved[$service]}" && "$(docker inspect -f '{{.State.Running}}' "${preserved[$service]}")" == true ]] || { echo "Service changed: $service" >&2; false; }
done
printf '%s\n' completed > "$bundle/state"
trap - ERR INT TERM
echo "Learning worker release complete: $bundle"
