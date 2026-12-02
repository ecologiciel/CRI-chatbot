#!/usr/bin/env bash
# Release a tested ingestion worker image while preserving every other service.
set -Eeuo pipefail
umask 077
DEPLOY_DIR=${DEPLOY_DIR:-/opt/chatbot-demo}
BACKUP_DIR=${BACKUP_DIR:-/root/chatbot-backups}
PROJECT=${COMPOSE_PROJECT_NAME:-chatbot-demo}
: "${EXPECTED_HEAD:?Expected source commit required}"
: "${CANDIDATE_WORKER:?Tested worker image required}"
: "${STAGED_BUNDLE:?Staged rollback image required}"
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
s=json.load(sys.stdin)["services"]; tag=s["ingestion-worker"]["image"]
if not re.fullmatch(r"[a-z0-9][a-z0-9._/:\-]*",tag): raise SystemExit("Invalid worker tag")
if any(item.get("image")==tag for name,item in s.items() if name!="ingestion-worker"): raise SystemExit("Worker tag is shared")
print(tag)')
mapfile -t worker_ids < <("${c[@]}" ps -q ingestion-worker)
[[ ${#worker_ids[@]} == 1 && "$(docker inspect -f '{{.State.Running}}' "${worker_ids[0]}")" == true ]] || { echo 'Expected exactly one running ingestion worker' >&2; exit 1; }
# This rollout's rollback image preserves the current absence of a probe.
# Refuse unknown existing probes instead of silently changing their behavior.
[[ "$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "${worker_ids[0]}")" == none ]] || { echo 'Existing worker healthcheck requires a different rollback procedure' >&2; exit 1; }
[[ "$STAGED_BUNDLE" =~ ^/[^[:space:]]*/ingestion-stage\.[a-zA-Z0-9]{8}$ && ! -L "$STAGED_BUNDLE" && -d "$STAGED_BUNDLE" ]] || exit 1
[[ "$(dirname "$STAGED_BUNDLE")" == "$BACKUP_DIR" ]] || exit 1
for file in state worker.image worker.original-tag worker.fallback-tag worker.service-tag; do
  [[ -f "$STAGED_BUNDLE/$file" && ! -L "$STAGED_BUNDLE/$file" ]] || exit 1
done
stage_state=$(<"$STAGED_BUNDLE/state")
[[ "$stage_state" == staged ]] || exit 1
original_image=$(<"$STAGED_BUNDLE/worker.image")
staged_original=$(<"$STAGED_BUNDLE/worker.original-tag")
staged_fallback=$(<"$STAGED_BUNDLE/worker.fallback-tag")
staged_tag=$(<"$STAGED_BUNDLE/worker.service-tag")
[[ "$staged_original" =~ ^chatbot-ingestion:stage-original-[a-zA-Z0-9]{8}$ && "$staged_fallback" =~ ^chatbot-ingestion:stage-fallback-[a-zA-Z0-9]{8}$ && "$staged_tag" == "$tag" ]] || exit 1
fallback_id=$(docker image inspect -f '{{.Id}}' "$staged_fallback")
[[ "$(docker image inspect -f '{{.Id}}' "$staged_original")" == "$original_image" && "$(docker image inspect -f '{{.Id}}' "$tag")" == "$fallback_id" ]] || exit 1
old=$(docker inspect -f '{{.Image}}' "${worker_ids[0]}")
[[ "$old" == "$original_image" || "$old" == "$fallback_id" ]] || exit 1
candidate=$(docker image inspect -f '{{.Id}}' "$CANDIDATE_WORKER")
[[ "$old" =~ ^sha256:[a-f0-9]{64}$ && "$candidate" =~ ^sha256:[a-f0-9]{64}$ && "$old" != "$candidate" ]] || exit 1
declare -A preserved
for service in backend agent-reply-worker purge-worker learning-worker whatsapp-inbox-worker whatsapp-relay dossier-import-worker dossier-outbox-worker; do
  id=$("${c[@]}" ps -q "$service")
  [[ -n "$id" && "$(docker inspect -f '{{.State.Running}}' "$id")" == true ]] || { echo "Unavailable: $service" >&2; exit 1; }
  preserved[$service]=$id
done
[[ "$(docker inspect -f '{{.State.Health.Status}}' "${preserved[backend]}")" == healthy ]] || exit 1
bundle=$(mktemp -d "$BACKUP_DIR/ingestion-worker-release.XXXXXXXX")
rollback_tag="chatbot-ingestion:rollback-${bundle##*.}"
original_tag="chatbot-ingestion:original-${bundle##*.}"
if docker image inspect "$rollback_tag" >/dev/null 2>&1 || docker image inspect "$original_tag" >/dev/null 2>&1; then echo 'Rollback tag already exists' >&2; exit 1; fi
docker tag "$original_image" "$original_tag"
docker tag "$fallback_id" "$rollback_tag"
rollback_image=$(docker image inspect -f '{{.Id}}' "$rollback_tag")
# Only the healthcheck may differ; compare image filesystem layers and all
# other runtime configuration without printing any environment values.
python3 - "$original_image" "$rollback_image" <<'PY'
import json, subprocess, sys
old, new = [json.loads(subprocess.check_output(["docker", "image", "inspect", image]))[0] for image in sys.argv[1:]]
assert old["RootFS"]["Layers"] == new["RootFS"]["Layers"]
left, right = dict(old["Config"]), dict(new["Config"])
left.pop("Healthcheck", None)
assert right.pop("Healthcheck", {}).get("Test") == ["NONE"]
assert left == right
PY
printf '%s\n' "$original_image" > "$bundle/worker.image"
printf '%s\n' "$rollback_tag" > "$bundle/worker.rollback-tag"
printf '%s\n' "$original_tag" > "$bundle/worker.original-tag"
printf '%s\n' prepared > "$bundle/state"
echo "Recovery bundle: $bundle"
changed=0
rollback(){
  local rc=$?; (( rc != 0 )) || rc=1
  trap - ERR INT TERM
  if (( changed )); then
    set +e
    docker tag "$rollback_image" "$tag" && "${c[@]}" up -d --no-deps --no-build --force-recreate ingestion-worker
    id=$("${c[@]}" ps -q ingestion-worker)
    if [[ -n "$id" && "$(docker inspect -f '{{.State.Running}}' "$id")" == true && "$(docker inspect -f '{{.Image}}' "$id")" == "$rollback_image" && "$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$id")" == none ]]; then
      printf '%s\n' rolled_back > "$bundle/state"; echo "Previous ingestion worker restored: $bundle" >&2
    else
      printf '%s\n' manual_recovery_required > "$bundle/state"; echo "Ingestion worker rollback needs attention: $bundle" >&2
    fi
  fi
  exit "$rc"
}
trap rollback ERR INT TERM
changed=1
docker tag "$candidate" "$tag"
printf '%s\n' starting_candidate > "$bundle/state"
"${c[@]}" up -d --no-deps --no-build --force-recreate ingestion-worker
id=$("${c[@]}" ps -q ingestion-worker)
[[ -n "$id" && "$(docker inspect -f '{{.State.Running}}' "$id")" == true && "$(docker inspect -f '{{.Image}}' "$id")" == "$candidate" ]] || { echo 'Unexpected ingestion worker' >&2; false; }
# A running container alone does not prove that ARQ completed startup.
ready=0
for attempt in $(seq 1 45); do
  [[ "$(docker inspect -f '{{.State.Running}}' "$id" 2>/dev/null)" == true ]] || break
  output=$(docker logs "$id" 2>&1) || output=""
  if [[ "$output" == *worker_started* ]]; then ready=1; break; fi
  sleep 2
done
[[ "$ready" == 1 ]] || { echo 'Ingestion worker startup marker unavailable' >&2; false; }
ready=0
for attempt in $(seq 1 45); do
  [[ "$(docker inspect -f '{{.State.Running}}' "$id" 2>/dev/null)" == true ]] || break
  health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$id")
  [[ "$health" == healthy ]] && { ready=1; break; }
  [[ "$health" == unhealthy || "$health" == none ]] && break
  sleep 2
done
[[ "$ready" == 1 ]] || { echo 'Ingestion worker heartbeat unavailable' >&2; false; }
for service in "${!preserved[@]}"; do
  [[ "$("${c[@]}" ps -q "$service")" == "${preserved[$service]}" && "$(docker inspect -f '{{.State.Running}}' "${preserved[$service]}")" == true ]] || { echo "Service changed: $service" >&2; false; }
done
printf '%s\n' completed > "$bundle/state"
trap - ERR INT TERM
echo "Ingestion worker release complete: $bundle"
