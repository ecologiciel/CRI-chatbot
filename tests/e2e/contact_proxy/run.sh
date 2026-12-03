#!/usr/bin/env bash
# A private synthetic Traefik/API fixture: no host ports, production data or sends.
set -Eeuo pipefail
root=$(git rev-parse --show-toplevel)
work=$(mktemp -d /tmp/contact-proxy.XXXXXXXX)
case "$work" in /tmp/contact-proxy.*) ;; *) exit 1;; esac
net="contact-proxy-${work##*.}"; api="$net-api"; proxy="$net-proxy"
api_image=${FIXTURE_API_IMAGE:?fixture API image required}
[[ "$api_image" == chatbot-audit:contact-proxy-* ]] || exit 1
docker image inspect "$api_image" traefik:v3.7.20 >/dev/null
if docker network inspect "$net" >/dev/null 2>&1 || docker inspect "$api" >/dev/null 2>&1 || docker inspect "$proxy" >/dev/null 2>&1; then rmdir "$work"; exit 1; fi
docker network create --internal "$net" >/dev/null
cleanup() {
  rc=$?
  if ((rc)); then docker logs --tail 15 "$api" 2>&1 || true; docker logs --tail 15 "$proxy" 2>&1 || true; fi
  docker rm -f "$api" "$proxy" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
  rmdir "$work"
}
trap cleanup EXIT
docker run -d --name "$api" --network "$net" --network-alias fixture-api \
  -e PYTHONPATH=/app -v "$root/backend/tests:/app/tests:ro" --entrypoint python "$api_image" \
  -m uvicorn tests.test_contact_upload_limit:fixture_app --factory --host 0.0.0.0 --port 8000 >/dev/null
docker run -d --name "$proxy" --network "$net" --network-alias fixture-proxy \
  -v "$root/tests/e2e/contact_proxy/routes.yml:/etc/fixture.yml:ro" traefik:v3.7.20 \
  --entrypoints.web.address=:8080 --providers.file.filename=/etc/fixture.yml >/dev/null
ready=0
for i in $(seq 1 40); do
  if docker exec "$api" python -c 'import urllib.request;urllib.request.urlopen("http://127.0.0.1:8000/openapi.json",timeout=2)' >/dev/null 2>&1; then ready=1; break; fi
  sleep 1
done
[[ "$ready" == 1 ]]
ready=0
for i in $(seq 1 40); do
  if docker exec "$api" python -c 'import http.client;c=http.client.HTTPConnection("fixture-proxy",8080,timeout=2);c.request("GET","/api/v1/contacts/import");assert c.getresponse().status==405' >/dev/null 2>&1; then ready=1; break; fi
  sleep 1
done
[[ "$ready" == 1 ]]
docker run --rm --network "$net" -e PYTHONPATH=/app -e TEST_CONTACT_PROXY=1 \
  -v "$root/backend/tests:/app/tests:ro" -v "$root/backend/pyproject.toml:/app/pyproject.toml:ro" \
  --entrypoint python "$api_image" -m pytest -q -p no:cacheprovider tests/test_contact_upload_proxy.py
echo CONTACT_PROXY_LIMIT_FIXTURE_OK
