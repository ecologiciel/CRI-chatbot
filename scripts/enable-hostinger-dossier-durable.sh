#!/usr/bin/env bash
# Empty-install dossier cutover. Resume forward after the persistent commit marker.
# Never run until the exact candidate and this procedure have been rehearsed.
set -Eeuo pipefail
umask 077
DEPLOY_DIR=${DEPLOY_DIR:-/opt/chatbot-demo}
BACKUP_DIR=${BACKUP_DIR:-/root/chatbot-backups}
PROJECT=${COMPOSE_PROJECT_NAME:-chatbot-demo}
MODE=${1:-start}
[[ "$MODE" == start || "$MODE" == --recover ]] || { echo 'Invalid mode' >&2; exit 2; }
[[ "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || exit 2
cd "$DEPLOY_DIR"
[[ -f .env.demo && ! -L .env.demo && -d "$BACKUP_DIR" && ! -L "$BACKUP_DIR" ]] || exit 1
[[ ! -L .kms-rotation.lock && ! -L .kms-maintenance && ! -e .kms-maintenance/journal && ! -L .kms-maintenance/journal ]] || exit 1
[[ ! -L "$BACKUP_DIR/.cold-backup.lock" && ! -e "$BACKUP_DIR/.cold-backup-services" && ! -L "$BACKUP_DIR/.cold-backup-services" ]] || exit 1
exec 8> .kms-rotation.lock; flock -x -n 8 || { echo 'KMS maintenance in progress' >&2; exit 1; }
exec 9> "$BACKUP_DIR/.cold-backup.lock"; flock -x -n 9 || { echo 'Backup in progress' >&2; exit 1; }
# An expired backup must stop a new cutover, but must never prevent recovery
# of an already interrupted cutover and leave the API unavailable.
if [[ "$MODE" == start ]]; then
  BACKUP_DIR="$BACKUP_DIR" BACKUP_VERIFY_HASH=1 bash scripts/backup/check-hostinger-backup.sh
fi
journal="$DEPLOY_DIR/.dossier-cutover"
[[ ! -L "$journal" ]] || exit 1
c=(docker compose --project-name "$PROJECT" --env-file .env.demo -f docker-compose.hostinger.yml -f docker-compose.hostinger.local.yml --profile whatsapp-durable --profile agent-replies --profile local-wa-relay --profile dossier-import --profile dossier-outbox)
write_state() {
  printf '%s\n' "$1" > "$journal/state.new"
  chmod 600 "$journal/state.new"
  sync -f "$journal/state.new"
  mv -f -- "$journal/state.new" "$journal/state"
  sync -f "$journal"
}
check_fence() {
  local mode=$1
  local -a ids=()
  mapfile -t ids < <(docker ps -q)
  (( ${#ids[@]} > 0 ))
  if [[ "$mode" == stopped ]]; then
    docker inspect "${ids[@]}" | python3 backend/app/scripts/validate_cutover_containers.py --project "$PROJECT" --network "$data_network" --api-stopped
  elif [[ "$mode" == durable ]]; then
    docker inspect "${ids[@]}" | python3 backend/app/scripts/validate_cutover_containers.py --project "$PROJECT" --network "$data_network" --durable --api-either
  else
    docker inspect "${ids[@]}" | python3 backend/app/scripts/validate_cutover_containers.py --project "$PROJECT" --network "$data_network"
  fi
}
forward() {
  # This phase is irreversible without reconciliation: new requests may exist.
  if ! check_fence durable; then
    write_state reconciliation_required
    echo 'Unexpected data-network process; reconciliation required' >&2
    return 1
  fi
  [[ -f "$journal/env.before" && ! -L "$journal/env.before" ]] || return 1
  # A legacy API restarted after the marker could have produced old work.
  # Stop it and require reconciliation before starting any durable worker.
  local existing_api
  existing_api=$("${c[@]}" ps -q backend)
  if [[ -n "$existing_api" && "$(docker inspect -f '{{.State.Running}}' "$existing_api")" == true ]]; then
    if [[ "$(docker inspect -f '{{.Image}}' "$existing_api")" != "$candidate" ]]; then
      "${c[@]}" stop -t 120 backend
      write_state reconciliation_required
      echo 'Previous API was restarted during cutover; reconciliation required' >&2
      return 1
    fi
    if ! "${c[@]}" exec -T backend python -c 'from app.core.config import get_settings; s=get_settings(); assert s.notification_outbox_enabled and s.dossier_durable_import_enabled'; then
      "${c[@]}" stop -t 120 backend
      write_state reconciliation_required
      echo 'API mode changed during cutover; reconciliation required' >&2
      return 1
    fi
  fi
  local next="$DEPLOY_DIR/.env.demo.cutover-new"
  [[ ! -L "$next" && ( ! -e "$next" || -f "$next" ) ]] || return 1
  cp -p -- "$journal/env.before" "$next"
  printf '\nNOTIFICATION_OUTBOX_ENABLED=true\nDOSSIER_DURABLE_IMPORT_ENABLED=true\n' >> "$next"
  chmod 600 "$next"; sync -f "$next"
  # Do not discard unrelated configuration edits made during an interruption.
  if ! cmp -s .env.demo "$journal/env.before" && ! cmp -s .env.demo "$next"; then
    echo 'Environment changed during cutover; recovery refused' >&2
    return 1
  fi
  mv -f -- "$next" .env.demo; sync -f "$DEPLOY_DIR"
  docker tag "$candidate" "$api_tag"
  docker tag "$candidate" "$import_tag"
  docker tag "$candidate" "$outbox_tag"
  for service in dossier-import-worker dossier-outbox-worker; do
    local worker
    worker=$("${c[@]}" ps -q "$service")
    if [[ -n "$worker" && "$(docker inspect -f '{{.State.Running}}' "$worker")" == true ]]; then
      if [[ "$(docker inspect -f '{{.Image}}' "$worker")" != "$candidate" ]]; then
        write_state reconciliation_required
        echo 'Unexpected running worker image; reconciliation required' >&2
        return 1
      fi
      "${c[@]}" exec -T "$service" python -c 'from app.core.config import get_settings; s=get_settings(); assert s.dossier_durable_import_enabled and s.notification_outbox_enabled'
    else
      "${c[@]}" up -d --no-deps --no-build "$service"
      worker=$("${c[@]}" ps -q "$service")
      [[ -n "$worker" && "$(docker inspect -f '{{.State.Running}}' "$worker")" == true && "$(docker inspect -f '{{.Image}}' "$worker")" == "$candidate" ]] || return 1
    fi
  done
  local current_api
  current_api=$("${c[@]}" ps -q backend)
  if [[ -n "$current_api" && "$(docker inspect -f '{{.State.Running}}' "$current_api")" == true ]]; then
    if [[ "$(docker inspect -f '{{.Image}}' "$current_api")" != "$candidate" ]]; then
      "${c[@]}" stop -t 120 backend
      write_state reconciliation_required
      echo 'Previous API was restarted during cutover; reconciliation required' >&2
      return 1
    fi
  else
    "${c[@]}" up -d --no-deps --no-build --wait --wait-timeout 120 backend
  fi
  "${c[@]}" exec -T backend python -m app.scripts.healthcheck
  "${c[@]}" exec -T backend python -c 'from app.core.config import get_settings; s=get_settings(); assert s.dossier_durable_import_enabled and s.notification_outbox_enabled and s.whatsapp_config_require_encryption and s.agent_reply_outbox_enabled and s.whatsapp_durable_inbox_enabled and s.whatsapp_tenant_webhook_enabled'
  # A heartbeat left by an earlier worker can remain for 45 seconds.
  sleep 46
  "${c[@]}" exec -T backend python -c 'import asyncio; from app.core.redis import init_redis,close_redis,get_redis; from app.core.arq import DOSSIER_IMPORT_HEARTBEAT; from app.services.notification.presence import HEARTBEAT_KEY
async def check():
 await init_redis()
 try: return bool(await get_redis().exists(DOSSIER_IMPORT_HEARTBEAT)) and bool(await get_redis().exists(HEARTBEAT_KEY))
 finally: await close_redis()
assert asyncio.run(check())'
  for service in dossier-import-worker dossier-outbox-worker; do
    local worker
    worker=$("${c[@]}" ps -q "$service")
    [[ -n "$worker" && "$(docker inspect -f '{{.State.Running}}' "$worker")" == true && "$(docker inspect -f '{{.Image}}' "$worker")" == "$candidate" ]] || return 1
  done
  write_state completed
  echo "Dossier durable mode started; heartbeats do not prove delivery. Journal: $journal"
}
if [[ "$MODE" == --recover ]]; then
  [[ -d "$journal" && ! -L "$journal/state" && ! -L "$journal/metadata" && -f "$journal/state" && -f "$journal/metadata" ]] || exit 1
  mapfile -t metadata < "$journal/metadata"
  [[ ${#metadata[@]} == 8 && "${metadata[7]}" == "$PROJECT" ]] || exit 1
  expected=${metadata[0]}; candidate=${metadata[1]}; old=${metadata[2]}
  api_tag=${metadata[3]}; import_tag=${metadata[4]}; outbox_tag=${metadata[5]}; data_network=${metadata[6]}
  [[ "$data_network" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] || exit 1
  [[ "$(git rev-parse HEAD)" == "$expected" && -z "$(git status --porcelain --untracked-files=no)" && "$candidate" =~ ^sha256:[a-f0-9]{64}$ && "$old" =~ ^sha256:[a-f0-9]{64}$ ]] || exit 1
  for tag in "$api_tag" "$import_tag" "$outbox_tag"; do [[ "$tag" =~ ^[a-z0-9][a-z0-9._/:\-]*$ ]] || exit 1; done
  [[ "$api_tag" != "$import_tag" && "$api_tag" != "$outbox_tag" && "$import_tag" != "$outbox_tag" ]] || exit 1
  state=$(cat "$journal/state")
  case "$state" in
    prepared|stopping|fenced)
      cmp -s .env.demo "$journal/env.before" || { echo 'Environment changed; recovery refused' >&2; exit 1; }
      docker tag "$old" "$api_tag"
      "${c[@]}" up -d --no-deps --no-build --force-recreate --wait --wait-timeout 120 backend
      "${c[@]}" exec -T backend python -m app.scripts.healthcheck
      write_state rolled_back
      echo "Previous API restored; inspect journal before another attempt: $journal"
      ;;
    committing|forward_recovery_required)
      forward
      ;;
    reconciliation_required) echo 'Manual reconciliation required before recovery' >&2; exit 1 ;;
    completed|rolled_back) echo "No recovery needed: $state" ;;
    *) echo 'Unrecognised recovery state' >&2; exit 1 ;;
  esac
  exit 0
fi
: "${EXPECTED_HEAD:?Expected source commit required}" "${CANDIDATE_API:?Tested image required}"
[[ ! -e "$journal" && "$(git rev-parse HEAD)" == "$EXPECTED_HEAD" && -z "$(git status --porcelain --untracked-files=no)" ]] || { echo 'Existing journal or unexpected source' >&2; exit 1; }
if grep -Eq '^[[:space:]]*(export[[:space:]]+)?(NOTIFICATION_OUTBOX_ENABLED|DOSSIER_DURABLE_IMPORT_ENABLED)[[:space:]]*=' .env.demo; then
  echo 'Existing durable settings require separate handling' >&2; exit 1
fi
mapfile -t conf < <("${c[@]}" config --format json | python3 -c 'import json,sys
x=json.load(sys.stdin); s=x["services"]; common=set(s["backend"]["networks"]) & set(s["postgres"]["networks"]) & set(s["redis"]["networks"]) & set(s["minio"]["networks"])
assert len(common)==1
print(x["networks"][common.pop()]["name"])
for n in ("backend","dossier-import-worker","dossier-outbox-worker"): print(s[n]["image"])')
[[ ${#conf[@]} == 4 ]] || exit 1
data_network=${conf[0]}; api_tag=${conf[1]}; import_tag=${conf[2]}; outbox_tag=${conf[3]}
[[ "$data_network" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] || exit 1
for tag in "$api_tag" "$import_tag" "$outbox_tag"; do [[ "$tag" =~ ^[a-z0-9][a-z0-9._/:\-]*$ ]] || exit 1; done
[[ "$api_tag" != "$import_tag" && "$api_tag" != "$outbox_tag" && "$import_tag" != "$outbox_tag" ]] || exit 1
for tag in "$import_tag" "$outbox_tag"; do if docker image inspect "$tag" >/dev/null 2>&1; then echo 'Worker image tag already exists' >&2; exit 1; fi; done
candidate=$(docker image inspect -f '{{.Id}}' "$CANDIDATE_API")
api=$("${c[@]}" ps -q backend)
old=$(docker inspect -f '{{.Image}}' "$api")
[[ "$candidate" =~ ^sha256:[a-f0-9]{64}$ && "$old" =~ ^sha256:[a-f0-9]{64}$ && "$(docker image inspect -f '{{.Id}}' "$api_tag")" == "$old" ]] || exit 1
"${c[@]}" exec -T backend python -c 'from app.core.config import get_settings; s=get_settings(); assert not s.dossier_durable_import_enabled and not s.notification_outbox_enabled and s.whatsapp_config_require_encryption and s.agent_reply_outbox_enabled and s.whatsapp_durable_inbox_enabled and s.whatsapp_tenant_webhook_enabled'
check_fence running
mkdir -m 700 "$journal"
sync -f "$DEPLOY_DIR"
cp -p -- .env.demo "$journal/env.before"; chmod 600 "$journal/env.before"; sync -f "$journal/env.before"
rollback_tag="chatbot-demo-api:dossier-cutover-$(date -u +%Y%m%d%H%M%S)-$$"
if docker image inspect "$rollback_tag" >/dev/null 2>&1; then echo 'Rollback tag already exists' >&2; exit 1; fi
docker tag "$old" "$rollback_tag"
printf '%s\n' "$rollback_tag" > "$journal/rollback-tag"; sync -f "$journal/rollback-tag"
printf '%s\n' "$EXPECTED_HEAD" "$candidate" "$old" "$api_tag" "$import_tag" "$outbox_tag" "$data_network" "$PROJECT" > "$journal/metadata"; chmod 600 "$journal/metadata"; sync -f "$journal/metadata"; sync -f "$journal"
write_state prepared
trap 'echo "Cutover interrupted; run --recover using the persisted journal: $journal" >&2' ERR
trap 'exit 130' INT
trap 'exit 143' TERM
write_state stopping
"${c[@]}" stop -t 120 backend
[[ "$(docker inspect -f '{{.State.Running}}' "$api")" == false ]] || exit 1
check_fence stopped
# All old producers must be stopped before this read-only inventory.
docker run --rm --network "$data_network" --env-file .env.demo -e POSTGRES_HOST=postgres -e REDIS_HOST=redis -e MINIO_ENDPOINT=minio:9000 --entrypoint python "$candidate" -m app.scripts.check_dossier_cutover
check_fence stopped
write_state fenced
# The marker must be durable before changing flags or admitting new requests.
write_state committing
forward
trap - ERR INT TERM
