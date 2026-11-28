#!/usr/bin/env bash
# Synthetic watchdog test; all files are scoped to this temporary directory.
set -Eeuo pipefail
root=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
fixture=$(mktemp -d /tmp/codex-dossier-watchdog.XXXXXXXX)
cleanup() { case "$fixture" in /tmp/codex-dossier-watchdog.*) rm -rf -- "$fixture" ;; *) exit 1 ;; esac; }
trap cleanup EXIT
mkdir -p "$fixture/deploy/scripts" "$fixture/backups"
cat > "$fixture/deploy/scripts/enable-hostinger-dossier-durable.sh" <<'SH'
#!/usr/bin/env bash
[[ "$1" == --recover ]]
printf '%s\n' invoked >> "$DEPLOY_DIR/invocations"
SH
export DEPLOY_DIR="$fixture/deploy" BACKUP_DIR="$fixture/backups"
bash "$root/hostinger-dossier-recovery-guard.sh"
[[ -f "$BACKUP_DIR/.dossier-watchdog.heartbeat" && ! -e "$DEPLOY_DIR/invocations" ]]
mkdir "$DEPLOY_DIR/.dossier-cutover"
for state in completed rolled_back; do
  printf '%s\n' "$state" > "$DEPLOY_DIR/.dossier-cutover/state"
  bash "$root/hostinger-dossier-recovery-guard.sh"
  [[ ! -e "$DEPLOY_DIR/invocations" ]]
done
printf '%s\n' reconciliation_required > "$DEPLOY_DIR/.dossier-cutover/state"
if bash "$root/hostinger-dossier-recovery-guard.sh" >/dev/null 2>&1; then echo 'Reconciliation was bypassed' >&2; exit 1; fi
[[ ! -e "$DEPLOY_DIR/invocations" ]]
printf '%s\n' committing > "$DEPLOY_DIR/.dossier-cutover/state"
mkfifo "$fixture/release"
(flock -x 9; touch "$fixture/held"; read -r _ < "$fixture/release") 9>"$DEPLOY_DIR/.kms-rotation.lock" &
holder=$!
for i in $(seq 1 100); do [[ -f "$fixture/held" ]] && break; sleep .05; done
[[ -f "$fixture/held" ]]
bash "$root/hostinger-dossier-recovery-guard.sh"
[[ ! -e "$DEPLOY_DIR/invocations" ]]
kill "$holder" 2>/dev/null || true; wait "$holder" 2>/dev/null || true
bash "$root/hostinger-dossier-recovery-guard.sh"
[[ "$(cat "$DEPLOY_DIR/invocations")" == invoked ]]
echo DOSSIER_RECOVERY_WATCHDOG_OK
