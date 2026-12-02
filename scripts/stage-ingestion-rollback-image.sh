#!/usr/bin/env bash
# Prepare a healthcheck-free rollback image without restarting any service.
set -Eeuo pipefail
umask 077
DEPLOY_DIR=${DEPLOY_DIR:-/opt/chatbot-demo}
BACKUP_DIR=${BACKUP_DIR:-/root/chatbot-backups}
PROJECT=${COMPOSE_PROJECT_NAME:-chatbot-demo}
: "${EXPECTED_HEAD:?Expected source commit required}"
[[ "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || exit 1
cd "$DEPLOY_DIR"
[[ -f .env.demo && ! -L .env.demo && -d "$BACKUP_DIR" && ! -L "$BACKUP_DIR" ]] || exit 1
[[ ! -L .kms-rotation.lock && ! -L .kms-maintenance && ! -e .kms-maintenance/journal && ! -L .kms-maintenance/journal ]] || exit 1
[[ ! -L "$BACKUP_DIR/.cold-backup.lock" && ! -e "$BACKUP_DIR/.cold-backup-services" && ! -L "$BACKUP_DIR/.cold-backup-services" ]] || exit 1
exec 8> .kms-rotation.lock; flock -x -n 8 || exit 1
if [[ -e "$DEPLOY_DIR/.dossier-cutover" || -L "$DEPLOY_DIR/.dossier-cutover" ]]; then
  [[ -d "$DEPLOY_DIR/.dossier-cutover" && ! -L "$DEPLOY_DIR/.dossier-cutover" && -f "$DEPLOY_DIR/.dossier-cutover/state" && ! -L "$DEPLOY_DIR/.dossier-cutover/state" ]] || exit 1
  cutover_state=$(<"$DEPLOY_DIR/.dossier-cutover/state")
  [[ "$cutover_state" == completed || "$cutover_state" == rolled_back ]] || exit 1
fi
exec 9> "$BACKUP_DIR/.cold-backup.lock"; flock -x -n 9 || exit 1
[[ "$(git rev-parse HEAD)" == "$EXPECTED_HEAD" && -z "$(git status --porcelain --untracked-files=no)" ]] || exit 1
BACKUP_DIR="$BACKUP_DIR" BACKUP_VERIFY_HASH=1 bash scripts/backup/check-hostinger-backup.sh
c=(docker compose --project-name "$PROJECT" --env-file .env.demo -f docker-compose.hostinger.yml -f docker-compose.hostinger.local.yml --profile whatsapp-durable --profile agent-replies --profile local-wa-relay --profile dossier-import --profile dossier-outbox)
tag=$("${c[@]}" config --no-interpolate --format json | python3 -c '
import json,re,sys
s=json.load(sys.stdin)["services"]; tag=s["ingestion-worker"]["image"]
if not re.fullmatch(r"[a-z0-9][a-z0-9._/:\-]*",tag): raise SystemExit("Invalid worker tag")
if any(v.get("image")==tag for k,v in s.items() if k!="ingestion-worker"): raise SystemExit("Worker tag is shared")
print(tag)')
mapfile -t ids < <("${c[@]}" ps -q ingestion-worker)
[[ ${#ids[@]} == 1 && "$(docker inspect -f '{{.State.Running}}' "${ids[0]}")" == true ]] || exit 1
[[ "$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "${ids[0]}")" == none ]] || exit 1
old=$(docker inspect -f '{{.Image}}' "${ids[0]}")
[[ "$old" =~ ^sha256:[a-f0-9]{64}$ && "$(docker image inspect -f '{{.Id}}' "$tag")" == "$old" ]] || exit 1
bundle=$(mktemp -d "$BACKUP_DIR/ingestion-stage.XXXXXXXX")
original="chatbot-ingestion:stage-original-${bundle##*.}"
fallback="chatbot-ingestion:stage-fallback-${bundle##*.}"
if docker image inspect "$original" >/dev/null 2>&1 || docker image inspect "$fallback" >/dev/null 2>&1; then exit 1; fi
docker tag "$old" "$original"
printf 'FROM %s\nHEALTHCHECK NONE\n' "$original" > "$bundle/Dockerfile"
docker build -q -t "$fallback" "$bundle" >/dev/null
fallback_id=$(docker image inspect -f '{{.Id}}' "$fallback")
python3 - "$old" "$fallback_id" <<'PY'
import json, subprocess, sys
old, new = [json.loads(subprocess.check_output(["docker", "image", "inspect", i]))[0] for i in sys.argv[1:]]
assert old["RootFS"]["Layers"] == new["RootFS"]["Layers"]
left, right = dict(old["Config"]), dict(new["Config"])
left.pop("Healthcheck", None)
assert right.pop("Healthcheck", {}).get("Test") == ["NONE"]
assert left == right
PY
printf '%s\n' "$old" > "$bundle/worker.image"
printf '%s\n' "$original" > "$bundle/worker.original-tag"
printf '%s\n' "$fallback" > "$bundle/worker.fallback-tag"
printf '%s\n' "$tag" > "$bundle/worker.service-tag"
printf '%s\n' prepared > "$bundle/state"
# Even a hard stop after this retag leaves the running process untouched and
# later recreations use the same application layers with healthcheck disabled.
docker tag "$fallback_id" "$tag"
[[ "$(docker image inspect -f '{{.Id}}' "$tag")" == "$fallback_id" ]]
[[ "$("${c[@]}" ps -q ingestion-worker)" == "${ids[0]}" && "$(docker inspect -f '{{.Image}}' "${ids[0]}")" == "$old" ]]
printf '%s\n' staged > "$bundle/state"
echo "Ingestion rollback image staged: $bundle"
