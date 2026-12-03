#!/usr/bin/env bash
# Runs ONLY synthetic data on an isolated Docker network; never touches prod volumes.
set -Eeuo pipefail
fixture_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
work=$(mktemp -d /tmp/multi-ui-e2e.XXXXXXXX)
case "$work" in /tmp/multi-ui-e2e.*) ;; *) exit 1;; esac
net="multi-ui-${work##*.}"
db="$net-db"; redis="$net-redis"; minio="$net-minio"; qdrant="$net-qdrant"
api="$net-api"; admin="$net-admin"; worker="$net-worker"
cleanup(){
  rc=$?
  if ((rc)); then
    echo FIXTURE_API_DIAGNOSTIC
    docker logs --tail 40 "$api" 2>&1 || true
    echo FIXTURE_WORKER_DIAGNOSTIC
    docker logs --tail 40 "$worker" 2>&1 || true
    echo FIXTURE_ADMIN_DIAGNOSTIC
    docker logs --tail 15 "$admin" 2>&1 || true
  fi
  docker rm -f "$api" "$admin" "$worker" "$db" "$redis" "$minio" "$qdrant" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
  rm -rf -- "$work"
}
api_image=${FIXTURE_API_IMAGE:?candidate API image required}
admin_image=${FIXTURE_ADMIN_IMAGE:?candidate admin image required}
[[ "$api_image" == chatbot-audit:multi-api-* && "$admin_image" == chatbot-audit:multi-ui-* ]] || exit 1
docker image inspect "$api_image" "$admin_image" >/dev/null
if docker network inspect "$net" >/dev/null 2>&1; then rmdir "$work"; exit 1; fi
for name in "$api" "$admin" "$worker" "$db" "$redis" "$minio" "$qdrant"; do
  if docker inspect "$name" >/dev/null 2>&1; then rmdir "$work"; exit 1; fi
done
docker network create --internal "$net" >/dev/null
trap cleanup EXIT
docker run -d --name "$db" --network "$net" --network-alias fixture-db -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture-pass -e POSTGRES_DB=ragtest_multi_ui postgres:16-alpine >/dev/null
docker run -d --name "$redis" --network "$net" --network-alias fixture-redis redis:7-alpine redis-server --requirepass fixture-pass >/dev/null
docker run -d --name "$minio" --network "$net" --network-alias fixture-minio -e MINIO_ROOT_USER=fixtureuser -e MINIO_ROOT_PASSWORD=fixture-pass dappros/minio:RELEASE.2025-09-07T16-13-09Z server /data >/dev/null
docker run -d --name "$qdrant" --network "$net" --network-alias fixture-qdrant qdrant/qdrant:v1.12.1 >/dev/null
ready=0
for i in $(seq 1 40); do if docker exec "$db" pg_isready -U fixture -d ragtest_multi_ui >/dev/null 2>&1; then ready=1; break; fi; sleep 1; done
[[ "$ready" == 1 ]]
common=(-e PYTHONPATH=/tmp:/app -e E2E_FIXTURE=1 -e GEMINI_API_KEY=fixture-key -e ENVIRONMENT=development
  -e POSTGRES_HOST=fixture-db -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture-pass -e POSTGRES_DB=ragtest_multi_ui
  -e REDIS_HOST=fixture-redis -e REDIS_PASSWORD=fixture-pass -e MINIO_ENDPOINT=fixture-minio:9000
  -e MINIO_ROOT_USER=fixtureuser -e MINIO_ROOT_PASSWORD=fixture-pass -e QDRANT_HOST=fixture-qdrant
  -e JWT_SECRET_KEY=fixture-secret-key-at-least-32-characters -e KMS_MASTER_KEY=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa)
cp "$fixture_dir/fixture_runtime.py" "$work/fixture_runtime.py"
cp "$fixture_dir/browser.cjs" "$work/browser.cjs"
cp "$fixture_dir/../demo_publication/seed.py" "$work/seed.py"
# The seed helper has its own strict fixture database check.
sed -i "s/ragtest_ui/ragtest_multi_ui/g" "$work/seed.py"
chmod 755 "$work"; chmod 644 "$work"/*.py "$work/browser.cjs"
docker run --rm --network "$net" "${common[@]}" "$api_image" alembic upgrade head >/dev/null
docker run --rm --network "$net" "${common[@]}" -v "$work/seed.py:/tmp/seed.py:ro" "$api_image" python /tmp/seed.py
docker run -d --name "$api" --network "$net" --network-alias fixture-api "${common[@]}" -v "$work/fixture_runtime.py:/tmp/fixture_runtime.py:ro" "$api_image" python /tmp/fixture_runtime.py >/dev/null
docker run -d --name "$worker" --network "$net" "${common[@]}" -v "$work/fixture_runtime.py:/tmp/fixture_runtime.py:ro" "$api_image" arq fixture_runtime.FixtureWorkerSettings >/dev/null
docker run -d --name "$admin" --network "$net" --network-alias fixture-admin -e HOSTNAME=0.0.0.0 "$admin_image" >/dev/null
ready=0
for i in $(seq 1 40); do if docker exec "$api" python -c 'import urllib.request;urllib.request.urlopen("http://127.0.0.1:8000/api/v1/health",timeout=2)' >/dev/null 2>&1; then ready=1; break; fi; sleep 1; done
[[ "$ready" == 1 ]]
docker run --rm --network "$net" --shm-size=512m -v "$work/browser.cjs:/tmp/browser.cjs:ro" codex-fixture-browser:1.56.1 node /tmp/browser.cjs
