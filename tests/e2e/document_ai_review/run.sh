set -Eeuo pipefail
fixture_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
work=$(mktemp -d /tmp/review-ui-e2e.XXXXXXXX)
net="review-ui-$(date +%s)-$$"; db="$net-db"; redis="$net-redis"; minio="$net-minio"; qdrant="$net-qdrant"; api="$net-api"; admin="$net-admin"
cleanup(){ rc=$?; if ((rc)); then echo FIXTURE_API_DIAGNOSTIC; docker logs --tail 35 "$api" 2>&1 || true; echo FIXTURE_ADMIN_DIAGNOSTIC; docker logs --tail 15 "$admin" 2>&1 || true; fi; docker rm -f "$api" "$admin" "$db" "$redis" "$minio" "$qdrant" >/dev/null 2>&1 || true; docker network rm "$net" >/dev/null 2>&1 || true; rm -rf "$work"; }
trap cleanup EXIT
cp "$fixture_dir/seed.py" "$work/seed.py"
cp "$fixture_dir/browser.cjs" "$work/browser.cjs"
chmod 755 "$work"; chmod 644 "$work/seed.py" "$work/browser.cjs"
docker network create --internal "$net" >/dev/null
docker run -d --name "$db" --network "$net" --network-alias fixture-db -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture-pass -e POSTGRES_DB=ragtest_ui postgres:16-alpine >/dev/null
docker run -d --name "$redis" --network "$net" --network-alias fixture-redis redis:7-alpine redis-server --requirepass fixture-pass >/dev/null
docker run -d --name "$minio" --network "$net" --network-alias fixture-minio -e MINIO_ROOT_USER=fixtureuser -e MINIO_ROOT_PASSWORD=fixture-pass dappros/minio:RELEASE.2025-09-07T16-13-09Z server /data >/dev/null
docker run -d --name "$qdrant" --network "$net" --network-alias fixture-qdrant qdrant/qdrant:v1.12.1 >/dev/null
for i in $(seq 1 40); do docker exec "$db" pg_isready -U fixture -d ragtest_ui >/dev/null 2>&1 && break; sleep 1; done
common=(-e PYTHONPATH=/app -e GEMINI_API_KEY=fixture-key -e ENVIRONMENT=development -e POSTGRES_HOST=fixture-db -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture-pass -e POSTGRES_DB=ragtest_ui -e REDIS_HOST=fixture-redis -e REDIS_PASSWORD=fixture-pass -e MINIO_ENDPOINT=fixture-minio:9000 -e MINIO_ROOT_USER=fixtureuser -e MINIO_ROOT_PASSWORD=fixture-pass -e QDRANT_HOST=fixture-qdrant -e JWT_SECRET_KEY=fixture-secret-key-at-least-32-characters -e KMS_MASTER_KEY=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa)
image=chatbot-demo-api:doc-review-stage-5827326
docker run --rm --network "$net" "${common[@]}" "$image" alembic upgrade head >/dev/null
docker run --rm --network "$net" "${common[@]}" -v "$work/seed.py:/tmp/seed.py:ro" "$image" python /tmp/seed.py
docker run -d --name "$api" --network "$net" --network-alias fixture-api "${common[@]}" "$image" uvicorn app.main:app --host 0.0.0.0 --port 8000 >/dev/null
docker run -d --name "$admin" --network "$net" --network-alias fixture-admin -e HOSTNAME=0.0.0.0 chatbot-admin:doc-review-stage-c7625a2 >/dev/null
for i in $(seq 1 40); do docker exec "$api" python -c 'import urllib.request;urllib.request.urlopen("http://127.0.0.1:8000/api/v1/health",timeout=2)' >/dev/null 2>&1 && break; sleep 1; done
docker run --rm --network "$net" --shm-size=512m -v "$work/browser.cjs:/tmp/browser.cjs:ro" codex-fixture-browser:1.56.1 node /tmp/browser.cjs
