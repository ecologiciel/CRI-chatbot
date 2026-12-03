#!/usr/bin/env bash
# Build a candidate from the running API image and test only with fake data.
set -Eeuo pipefail
root=$(git rev-parse --show-toplevel)
work=$(mktemp -d /tmp/web-incentives.XXXXXXXX)
case "$work" in /tmp/web-incentives.*) ;; *) exit 1;; esac
base="chatbot-audit:web-incentives-base-${work##*.}"
candidate="chatbot-audit:web-incentives-candidate-${work##*.}"
cleanup() { rm -f "$work/Dockerfile" "$work/baseline.log"; rmdir "$work"; }
trap cleanup EXIT
if docker image inspect "$base" >/dev/null 2>&1 || docker image inspect "$candidate" >/dev/null 2>&1; then exit 1; fi
old=$(docker inspect -f '{{.Image}}' chatbot-demo-backend-1)
[[ "$old" =~ ^sha256:[a-f0-9]{64}$ ]]
[[ "${EXPECTED_BASE_COMMIT:-}" =~ ^[a-f0-9]{40}$ ]]
docker tag "$old" "$base"
for name in router.py incentives_agent.py; do
  expected=$(git show "$EXPECTED_BASE_COMMIT:backend/app/services/orchestrator/$name" | sha256sum | cut -d' ' -f1)
  actual=$(docker run --rm --network none --entrypoint python "$base" -c \
    "import hashlib;print(hashlib.sha256(open('/app/app/services/orchestrator/$name','rb').read()).hexdigest())")
  [[ "$actual" == "$expected" ]] || { echo "Running API does not match expected base module" >&2; exit 1; }
done
run_tests() {
  local image=$1; shift
  docker run --rm --network none --no-healthcheck -e PYTHONPATH=/app \
    -e PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 -e ENVIRONMENT=development \
    -e POSTGRES_PASSWORD=fixture -e REDIS_PASSWORD=fixture -e MINIO_ROOT_PASSWORD=fixture \
    -v "$root/backend/tests:/app/tests:ro" --entrypoint python "$image" \
    -m pytest --noconftest -p pytest_asyncio.plugin -p no:cacheprovider -q "$@"
}
set +e
run_tests "$base" /app/tests/test_web_incentives_routing.py >"$work/baseline.log" 2>&1
rc=$?
set -e
[[ "$rc" == 1 ]] && grep -q '3 failed' "$work/baseline.log" || { cat "$work/baseline.log"; exit 1; }
for name in test_web_incentives_route_to_documentary_faq test_web_graph_uses_faq_without_incentive_navigation test_direct_non_whatsapp_agent_call_never_calls_sender_service; do
  grep -q "FAILED .*::$name" "$work/baseline.log" || { cat "$work/baseline.log"; exit 1; }
done
echo BASELINE_REPRODUCED_THREE_CHANNEL_FAILURES
cat >"$work/Dockerfile" <<EOF
FROM $base
COPY backend/app/services/orchestrator/router.py /app/app/services/orchestrator/router.py
COPY backend/app/services/orchestrator/incentives_agent.py /app/app/services/orchestrator/incentives_agent.py
EOF
docker build --network none -q -t "$candidate" -f "$work/Dockerfile" "$root" >/dev/null
run_tests "$candidate" /app/tests/test_web_incentives_routing.py /app/tests/test_orchestrator_graph.py \
  /app/tests/test_incentives_agent.py /app/tests/test_incentives_service.py /app/tests/test_web_escalation_truth.py
echo "CANDIDATE_IMAGE_ID=$(docker image inspect -f '{{.Id}}' "$candidate")"
echo "CANDIDATE_IMAGE_TAG=$candidate"
echo WEB_INCENTIVES_FIXTURE_OK
