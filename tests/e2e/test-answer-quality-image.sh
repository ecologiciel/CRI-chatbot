#!/usr/bin/env bash
# Test an experimental answer-quality image using only synthetic service mocks.
set -Eeuo pipefail
root=$(git rev-parse --show-toplevel)
work=$(mktemp -d /tmp/answer-quality.XXXXXXXX)
case "$work" in /tmp/answer-quality.*) ;; *) exit 1;; esac
base="chatbot-audit:answer-quality-base-${work##*.}"
candidate="chatbot-audit:answer-quality-candidate-${work##*.}"
cleanup() { rm -f "$work/Dockerfile"; rmdir "$work"; }
trap cleanup EXIT
[[ "${EXPECTED_BASE_COMMIT:-}" =~ ^[a-f0-9]{40}$ ]]
if docker image inspect "$base" >/dev/null 2>&1 || docker image inspect "$candidate" >/dev/null 2>&1; then exit 1; fi
old=$(docker inspect -f '{{.Image}}' chatbot-demo-backend-1)
[[ "$old" =~ ^sha256:[a-f0-9]{64}$ ]]
docker tag "$old" "$base"
expected=$(git show "$EXPECTED_BASE_COMMIT:backend/app/services/rag/generation.py" | sha256sum | cut -d' ' -f1)
actual=$(docker run --rm --network none --entrypoint python "$base" -c \
  "import hashlib;print(hashlib.sha256(open('/app/app/services/rag/generation.py','rb').read()).hexdigest())")
[[ "$actual" == "$expected" ]] || { echo 'Running generation module differs from expected base' >&2; exit 1; }
cat >"$work/Dockerfile" <<EOF
FROM $base
COPY backend/app/services/rag/claim_scope.py /app/app/services/rag/claim_scope.py
COPY backend/app/services/rag/language_quality.py /app/app/services/rag/language_quality.py
COPY backend/app/services/rag/generation.py /app/app/services/rag/generation.py
EOF
docker build --network none -q -t "$candidate" -f "$work/Dockerfile" "$root" >/dev/null
docker run --rm --network none --no-healthcheck -e PYTHONPATH=/app \
  -e PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 -e ENVIRONMENT=development \
  -e POSTGRES_PASSWORD=fixture -e REDIS_PASSWORD=fixture -e MINIO_ROOT_PASSWORD=fixture \
  -v "$root/backend/tests:/app/tests:ro" --entrypoint python "$candidate" \
  -m pytest --noconftest -p pytest_asyncio.plugin -p no:cacheprovider -q \
  /app/tests/test_claim_scope.py /app/tests/test_rag_generation.py \
  /app/tests/test_web_incentives_routing.py /app/tests/test_web_graph_side_effects.py
echo "CANDIDATE_IMAGE_ID=$(docker image inspect -f '{{.Id}}' "$candidate")"
echo "CANDIDATE_IMAGE_TAG=$candidate"
echo ANSWER_QUALITY_FIXTURE_OK
