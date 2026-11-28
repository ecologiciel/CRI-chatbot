#!/usr/bin/env bash
# Replace one durable inbox worker after draining active jobs.
set -Eeuo pipefail
umask 077
DEPLOY_DIR=${DEPLOY_DIR:-/opt/chatbot-demo}
BACKUP_DIR=${BACKUP_DIR:-/root/chatbot-backups}
PROJECT=${COMPOSE_PROJECT_NAME:-chatbot-demo}
: "${EXPECTED_HEAD:?Expected source commit required}"
: "${CANDIDATE_INBOX:?Tested inbox image required}"
[[ "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || exit 1
cd "$DEPLOY_DIR"
[[ -f .env.demo && ! -L .env.demo && -d "$BACKUP_DIR" && ! -L "$BACKUP_DIR" ]] || exit 1
[[ ! -L .kms-rotation.lock && ! -L .kms-maintenance && ! -e .kms-maintenance/journal && ! -L .kms-maintenance/journal ]] || exit 1
[[ ! -L "$BACKUP_DIR/.cold-backup.lock" && ! -e "$BACKUP_DIR/.cold-backup-services" && ! -L "$BACKUP_DIR/.cold-backup-services" ]] || exit 1
exec 8> .kms-rotation.lock; flock -x -n 8 || exit 1
# Refuse maintenance while a dossier cutover needs recovery. The shared
# maintenance lock is already held, so the journal cannot change concurrently.
if [[ -e "$DEPLOY_DIR/.dossier-cutover" || -L "$DEPLOY_DIR/.dossier-cutover" ]]; then
  [[ -d "$DEPLOY_DIR/.dossier-cutover" && ! -L "$DEPLOY_DIR/.dossier-cutover" && -f "$DEPLOY_DIR/.dossier-cutover/state" && ! -L "$DEPLOY_DIR/.dossier-cutover/state" ]] || { echo 'Unsafe dossier cutover journal' >&2; exit 1; }
  cutover_state=$(<"$DEPLOY_DIR/.dossier-cutover/state")
  [[ "$cutover_state" == completed || "$cutover_state" == rolled_back ]] || { echo 'Dossier cutover recovery required' >&2; exit 1; }
fi
exec 9> "$BACKUP_DIR/.cold-backup.lock"; flock -x -n 9 || exit 1
[[ "$(git rev-parse HEAD)" == "$EXPECTED_HEAD" && -z "$(git status --porcelain --untracked-files=no)" ]] || { echo 'Unexpected source tree' >&2; exit 1; }
BACKUP_DIR="$BACKUP_DIR" BACKUP_VERIFY_HASH=1 bash scripts/backup/check-hostinger-backup.sh
c=(docker compose --project-name "$PROJECT" --env-file .env.demo -f docker-compose.hostinger.yml -f docker-compose.hostinger.local.yml --profile whatsapp-durable --profile agent-replies --profile local-wa-relay --profile dossier-import --profile dossier-outbox)
tag=$("${c[@]}" config --no-interpolate --format json | python3 -c '
import json,re,sys
s=json.load(sys.stdin)["services"]; tag=s["whatsapp-inbox-worker"]["image"]
if not re.fullmatch(r"[a-z0-9][a-z0-9._/:\-]*",tag): raise SystemExit("Invalid worker image tag")
if any(item.get("image")==tag for name,item in s.items() if name!="whatsapp-inbox-worker"): raise SystemExit("Worker tag is shared")
print(tag)')
worker=$("${c[@]}" ps -q whatsapp-inbox-worker)
[[ -n "$worker" && "$(docker inspect -f '{{.State.Running}}' "$worker")" == true ]] || exit 1
old=$(docker inspect -f '{{.Image}}' "$worker")
new=$(docker image inspect -f '{{.Id}}' "$CANDIDATE_INBOX")
[[ "$old" =~ ^sha256:[a-f0-9]{64}$ && "$new" =~ ^sha256:[a-f0-9]{64}$ && "$new" != "$old" ]] || exit 1
[[ "$(docker image inspect -f '{{.Id}}' "$tag")" == "$old" ]] || { echo 'Worker tag differs from running image' >&2; exit 1; }
declare -A ids
for service in backend agent-reply-worker whatsapp-relay; do
  id=$("${c[@]}" ps -q "$service")
  [[ -n "$id" && "$(docker inspect -f '{{.State.Running}}' "$id")" == true ]] || exit 1
  ids[$service]=$id
done
bundle=$(mktemp -d "$BACKUP_DIR/inbox-release.XXXXXXXX")
rollback_tag="chatbot-wa-inbox:rollback-${bundle##*.}"
if docker image inspect "$rollback_tag" >/dev/null 2>&1; then exit 1; fi
docker tag "$old" "$rollback_tag"
printf '%s\n' "$old" > "$bundle/worker.image"
printf '%s\n' "$rollback_tag" > "$bundle/worker.rollback-tag"
printf '%s\n' prepared > "$bundle/state"
changed=0
rollback() {
  local rc=$?; (( rc != 0 )) || rc=1
  trap - ERR INT TERM
  if (( changed )); then
    set +e
    docker tag "$old" "$tag" && "${c[@]}" up -d --no-deps --no-build --force-recreate whatsapp-inbox-worker
    if [[ $? == 0 ]]; then printf '%s\n' rolled_back > "$bundle/state"; echo "Previous worker restored: $bundle" >&2
    else printf '%s\n' manual_recovery_required > "$bundle/state"; echo "Worker rollback needs attention: $bundle" >&2; fi
  fi
  exit "$rc"
}
trap rollback ERR INT TERM
changed=1
"${c[@]}" stop -t 420 whatsapp-inbox-worker
# Pending arrivals remain durable. Processing claims must finish before replacing the worker.
pending=$("${c[@]}" exec -T postgres sh -c 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -v ON_ERROR_STOP=1 -c "SELECT (SELECT count(*) FROM public.whatsapp_inbox_events WHERE state = '\''processing'\'') + (SELECT count(*) FROM public.whatsapp_status_events WHERE state = '\''processing'\'');"')
[[ "$pending" == 0 ]] || { echo 'Active claims require review before replacement' >&2; false; }
docker tag "$new" "$tag"
"${c[@]}" up -d --no-deps --no-build --force-recreate whatsapp-inbox-worker
new_worker=$("${c[@]}" ps -q whatsapp-inbox-worker)
[[ -n "$new_worker" && "$(docker inspect -f '{{.State.Running}}' "$new_worker")" == true && "$(docker inspect -f '{{.Image}}' "$new_worker")" == "$new" ]] || false
"${c[@]}" exec -T whatsapp-inbox-worker python -c 'from app.services.guardrails.pii_masker import PIIMasker; r=PIIMasker().mask("CIN ab123456 Tel 212612345678"); assert r.pii_count == 2 and "ab123456" not in r.masked_text and "212612345678" not in r.masked_text'
sleep 15
[[ "$(docker inspect -f '{{.State.Running}}' "$new_worker")" == true ]] || false
for service in "${!ids[@]}"; do
  [[ "$("${c[@]}" ps -q "$service")" == "${ids[$service]}" && "$(docker inspect -f '{{.State.Running}}' "${ids[$service]}")" == true ]] || false
done
printf '%s\n' completed > "$bundle/state"
trap - ERR INT TERM
echo "Inbox release complete: $bundle"
