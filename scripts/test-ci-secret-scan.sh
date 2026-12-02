set -Eeuo pipefail
w=$(mktemp -d /tmp/gitleaks-ci-fixture.XXXXXXXX)
trap 'rm -rf "$w"' EXIT
repo="$w/repo"; mkdir -p "$repo"; chmod 755 "$w" "$repo"
git -C "$repo" init -q
git -C "$repo" config user.name Fixture
git -C "$repo" config user.email fixture@example.com
printf 'fixture\n' > "$repo/clean.txt"
git -C "$repo" add clean.txt
git -C "$repo" commit -qm 'clean fixture'
image=zricethezav/gitleaks@sha256:b5918eb91b8d2473cec722f066abb4352e4ffdc4ec9f4283ec143aba9ec9ebc4
scan(){ docker run --rm --network none -e GIT_CONFIG_COUNT=1 -e GIT_CONFIG_KEY_0=safe.directory -e GIT_CONFIG_VALUE_0=/repo -v "$repo:/repo:ro" "$image" git /repo --log-opts=--all --redact=100 --no-banner --no-color; }
scan > "$w/clean.log" 2>&1 || { echo CLEAN_SCAN_FAILED; exit 1; }
# Synthetic value used only inside the disposable repository.
synthetic=$(python3 -c "import secrets; print('ghp_' + secrets.token_hex(18))")
printf 'synthetic_value="%s"\n' "$synthetic" > "$repo/leak.txt"
git -C "$repo" add leak.txt
git -C "$repo" commit -qm 'synthetic fixture'
set +e
scan > "$w/leak.log" 2>&1
rc=$?
set -e
[[ "$rc" == 1 ]] || { echo "DETECTION_FAILED code=$rc"; exit 1; }
if grep -Fq "$synthetic" "$w/leak.log"; then echo REDACTION_FAILED; exit 1; fi
echo CLEAN_SCAN_OK
echo SYNTHETIC_SECRET_DETECTED
echo LOG_REDACTION_OK
