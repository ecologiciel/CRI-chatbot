set -Eeuo pipefail
fixture_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=${FIXTURE_SOURCE_REPO:-$(git rev-parse --show-toplevel)}
ref=${FIXTURE_GIT_REF:-HEAD}
work=$(mktemp -d /tmp/publication-ui-e2e.XXXXXXXX)
net="publication-ui-$(date +%s)-$$"; db="$net-db"; redis="$net-redis"; minio="$net-minio"; qdrant="$net-qdrant"; api="$net-api"; admin="$net-admin"; image="fixture-publication-admin:$net"
cleanup(){ rc=$?; if ((rc)); then echo FIXTURE_API_DIAGNOSTIC; docker logs --tail 35 "$api" 2>&1 || true; echo FIXTURE_ADMIN_DIAGNOSTIC; docker logs --tail 15 "$admin" 2>&1 || true; fi; docker rm -f "$api" "$admin" "$db" "$redis" "$minio" "$qdrant" >/dev/null 2>&1 || true; docker network rm "$net" >/dev/null 2>&1 || true; docker image rm "$image" >/dev/null 2>&1 || true; rm -rf "$work"; }
trap cleanup EXIT
mkdir -p "$work/source"
git -C "$repo" archive "$ref" frontend | tar -x -C "$work/source"
cp "$fixture_dir/seed.py" "$work/seed.py"; cp "$fixture_dir/browser.cjs" "$work/browser.cjs"
git -C "$repo" show "$ref":backend/app/api/v1/tenant.py > "$work/tenant.py"
git -C "$repo" show "$ref":backend/app/schemas/tenant.py > "$work/schema.py"
git -C "$repo" show "$ref":backend/app/services/rag/evaluation_documents.py > "$work/eval.py"
chmod 755 "$work"; chmod 644 "$work"/*.py "$work/browser.cjs"
docker build -q -f "$work/source/frontend/docker/frontend.Dockerfile" --build-arg NEXT_PUBLIC_API_URL= --build-arg NEXT_PUBLIC_BASE_PATH=/admin -t "$image" "$work/source/frontend" >/dev/null
docker network create --internal "$net" >/dev/null
docker run -d --name "$db" --network "$net" --network-alias fixture-db -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture-pass -e POSTGRES_DB=ragtest_ui postgres:16-alpine >/dev/null
docker run -d --name "$redis" --network "$net" --network-alias fixture-redis redis:7-alpine redis-server --requirepass fixture-pass >/dev/null
docker run -d --name "$minio" --network "$net" --network-alias fixture-minio -e MINIO_ROOT_USER=fixtureuser -e MINIO_ROOT_PASSWORD=fixture-pass dappros/minio:RELEASE.2025-09-07T16-13-09Z server /data >/dev/null
docker run -d --name "$qdrant" --network "$net" --network-alias fixture-qdrant qdrant/qdrant:v1.12.1 >/dev/null
for i in $(seq 1 40); do docker exec "$db" pg_isready -U fixture -d ragtest_ui >/dev/null 2>&1 && break; sleep 1; done
api_image=$(docker inspect -f '{{.Image}}' chatbot-demo-backend-1)
common=(-e PYTHONPATH=/app -e GEMINI_API_KEY=fixture-key -e ENVIRONMENT=development -e POSTGRES_HOST=fixture-db -e POSTGRES_USER=fixture -e POSTGRES_PASSWORD=fixture-pass -e POSTGRES_DB=ragtest_ui -e REDIS_HOST=fixture-redis -e REDIS_PASSWORD=fixture-pass -e MINIO_ENDPOINT=fixture-minio:9000 -e MINIO_ROOT_USER=fixtureuser -e MINIO_ROOT_PASSWORD=fixture-pass -e QDRANT_HOST=fixture-qdrant -e JWT_SECRET_KEY=fixture-secret-key-at-least-32-characters -e KMS_MASTER_KEY=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa)
mount=(-v "$work/tenant.py:/app/app/api/v1/tenant.py:ro" -v "$work/schema.py:/app/app/schemas/tenant.py:ro" -v "$work/eval.py:/app/app/services/rag/evaluation_documents.py:ro")
docker run --rm --network "$net" "${common[@]}" "$api_image" alembic upgrade head >/dev/null
docker run --rm --network "$net" "${common[@]}" -v "$work/seed.py:/tmp/seed.py:ro" "$api_image" python /tmp/seed.py
docker run -d --name "$api" --network "$net" --network-alias fixture-api "${common[@]}" "${mount[@]}" "$api_image" uvicorn app.main:app --host 0.0.0.0 --port 8000 >/dev/null
docker run -d --name "$admin" --network "$net" --network-alias fixture-admin -e HOSTNAME=0.0.0.0 "$image" >/dev/null
for i in $(seq 1 40); do docker exec "$api" python -c 'import urllib.request;urllib.request.urlopen("http://127.0.0.1:8000/api/v1/health",timeout=2)' >/dev/null 2>&1 && break; sleep 1; done
docker run --rm --network "$net" --shm-size=512m -v "$work/browser.cjs:/tmp/browser.cjs:ro" codex-fixture-browser:1.56.1 node /tmp/browser.cjs
