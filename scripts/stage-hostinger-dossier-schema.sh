#!/usr/bin/env bash
# Apply only additive dossier tables; do not switch applications or enable workers.
set -Eeuo pipefail
umask 077
DEPLOY_DIR=${DEPLOY_DIR:-/opt/chatbot-demo}
BACKUP_DIR=${BACKUP_DIR:-/root/chatbot-backups}
PROJECT=${COMPOSE_PROJECT_NAME:-chatbot-demo}
: "${EXPECTED_HEAD:?Expected source commit required}"
: "${CANDIDATE_BACKEND:?Tested backend image required}"
[[ "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || exit 1
[[ "$CANDIDATE_BACKEND" =~ ^[a-z0-9][a-z0-9._/:\-]*$ ]] || exit 1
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
"${c[@]}" config --format json | python3 -c '
import json,sys
s=json.load(sys.stdin)["services"]["backend"]["environment"]
for key in ("NOTIFICATION_OUTBOX_ENABLED","DOSSIER_DURABLE_IMPORT_ENABLED"):
 if str(s.get(key,"false")).lower() not in ("false","0","no","off"): raise SystemExit("Durable features must remain disabled")'
services=$("${c[@]}" config --services)
for service in dossier-import-worker dossier-outbox-worker; do
  grep -Fxq "$service" <<< "$services" || continue
  id=$("${c[@]}" ps -q "$service")
  [[ -z "$id" || "$(docker inspect -f '{{.State.Running}}' "$id")" != true ]] || { echo "Worker active: $service" >&2; exit 1; }
done
api=$("${c[@]}" ps -q backend)
postgres=$("${c[@]}" ps -q postgres)
[[ -n "$api" && -n "$postgres" && "$(docker inspect -f '{{.State.Health.Status}}' "$api")" == healthy && "$(docker inspect -f '{{.State.Health.Status}}' "$postgres")" == healthy ]] || exit 1
docker inspect -f '{{json .Config.Env}}' "$api" | python3 -c '
import json,sys
env=dict(item.split("=",1) for item in json.load(sys.stdin) if "=" in item)
for key in ("NOTIFICATION_OUTBOX_ENABLED","DOSSIER_DURABLE_IMPORT_ENABLED"):
 if env.get(key,"false").lower() not in ("false","0","no","off"): raise SystemExit("Running API has durable features enabled")'
revision=$("${c[@]}" exec -T postgres sh -c 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -Atqc "SELECT version_num FROM public.alembic_version"')
[[ "$revision" == 0019d_reply ]] || { echo 'Unexpected database revision' >&2; exit 1; }
docker image inspect "$CANDIDATE_BACKEND" >/dev/null
bundle=$(mktemp -d "$BACKUP_DIR/dossier-schema.XXXXXXXX")
clone="dossier-schema-$(basename "$bundle" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9-')"
if docker inspect "$clone" >/dev/null 2>&1; then echo 'Restore fixture collision' >&2; exit 1; fi
printf 'services:\n  backend:\n    image: %s\n' "$CANDIDATE_BACKEND" > "$bundle/candidate.yml"
printf '%s\n' prepared > "$bundle/state"
cleanup() { docker rm -f "$clone" >/dev/null 2>&1 || true; }
failed() { local rc=$?; (( rc != 0 )) || rc=1; trap - ERR INT TERM; cleanup; printf '%s\n' migration_may_be_applied > "$bundle/state"; echo "Inspect database revision and recovery bundle: $bundle" >&2; exit "$rc"; }
trap failed ERR INT TERM
docker run -d --name "$clone" --network none --tmpfs /var/lib/postgresql/data:rw,size=1073741824 -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture-test -e POSTGRES_DB=ragtest_restore postgres:16-alpine >/dev/null
ready=0
for i in $(seq 1 60); do if docker exec "$clone" pg_isready -U fixture -d ragtest_restore >/dev/null 2>&1; then ready=1; break; fi; sleep 1; done
[[ "$ready" == 1 ]] || false
# Stream a consistent logical backup directly into an isolated tmpfs clone.
"${c[@]}" exec -T postgres sh -c 'PGOPTIONS="-c default_transaction_read_only=on" exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-acl -Fc' | docker exec -i "$clone" pg_restore -U fixture -d ragtest_restore --no-owner --no-acl --exit-on-error
[[ "$(docker exec "$clone" psql -U fixture -d ragtest_restore -At -v ON_ERROR_STOP=1 -c 'SELECT version_num FROM public.alembic_version')" == 0019d_reply ]] || false
cleanup
printf '%s\n' migrating > "$bundle/state"
"${c[@]}" -f "$bundle/candidate.yml" run --rm --no-deps --pull never --entrypoint python backend -m alembic upgrade 0019g_mapping
revision=$("${c[@]}" exec -T postgres sh -c 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -Atqc "SELECT version_num FROM public.alembic_version"')
[[ "$revision" == 0019g_mapping ]] || false
[[ "$("${c[@]}" ps -q backend)" == "$api" && "$(docker inspect -f '{{.State.Health.Status}}' "$api")" == healthy ]] || false
printf '%s\n' completed > "$bundle/state"
trap - ERR INT TERM
echo "Additive dossier schema staged; services unchanged: $bundle"
