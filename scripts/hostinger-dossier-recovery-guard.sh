#!/usr/bin/env bash
# Optional host watchdog for a crashed dossier cutover. This does not resolve
# ambiguous legacy events and never bypasses the cutover's authoritative lock.
set -Eeuo pipefail
umask 077
DEPLOY_DIR=${DEPLOY_DIR:-/opt/chatbot-demo}
BACKUP_DIR=${BACKUP_DIR:-/root/chatbot-backups}
[[ -d "$BACKUP_DIR" && ! -L "$BACKUP_DIR" && ! -L "$BACKUP_DIR/.dossier-watchdog.heartbeat" ]] || { echo 'Unsafe watchdog heartbeat path' >&2; exit 1; }
touch "$BACKUP_DIR/.dossier-watchdog.heartbeat"
chmod 600 "$BACKUP_DIR/.dossier-watchdog.heartbeat"
journal="$DEPLOY_DIR/.dossier-cutover"
[[ -e "$journal" || -L "$journal" ]] || exit 0
[[ -d "$journal" && ! -L "$journal" && -f "$journal/state" && ! -L "$journal/state" ]] || { echo 'Unsafe dossier cutover journal' >&2; exit 1; }
state=$(<"$journal/state")
case "$state" in
  completed|rolled_back) exit 0 ;;
  reconciliation_required) echo 'Dossier cutover requires manual reconciliation' >&2; exit 1 ;;
  prepared|stopping|fenced|committing|forward_recovery_required) ;;
  *) echo 'Unrecognised dossier cutover state' >&2; exit 1 ;;
esac
lock="$DEPLOY_DIR/.kms-rotation.lock"
[[ ! -L "$lock" ]] || { echo 'Unsafe maintenance lock' >&2; exit 1; }
exec 7> "$lock"
if ! flock -x -n 7; then exit 0; fi
flock -u 7
exec 7>&-
# The recovery process reacquires both authoritative locks itself; an operation
# starting after the probe therefore cannot race recovery.
exec timeout 300s bash "$DEPLOY_DIR/scripts/enable-hostinger-dossier-durable.sh" --recover
