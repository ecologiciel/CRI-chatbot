#!/usr/bin/env bash
# A private synthetic Traefik/API fixture: no host ports, production data or sends.
set -Eeuo pipefail
root=$(git rev-parse --show-toplevel)
work=$(mktemp -d /tmp/contact-proxy.XXXXXXXX)
case "$work" in /tmp/contact-proxy.*) ;; *) exit 1;; esac
net="contact-proxy-${work##*.}"; api="$net-api"; proxy="$net-proxy"
mkdir -m 700 "$work/proxy-tmp"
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
  rmdir "$work/proxy-tmp" "$work"
}
trap cleanup EXIT
docker run -d --name "$api" --network "$net" --network-alias fixture-api \
  -e PYTHONPATH=/app -v "$root/backend/tests:/app/tests:ro" --entrypoint python "$api_image" \
  -m uvicorn tests.test_contact_upload_limit:fixture_app --factory --host 0.0.0.0 --port 8000 >/dev/null
docker run -d --name "$proxy" --network "$net" --network-alias fixture-proxy \
  -v "$work/proxy-tmp:/tmp" -e TMPDIR=/tmp \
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
docker exec "$api" python -c '
import socket, time
s = socket.create_connection(("fixture-proxy", 8080), timeout=10)
s.sendall(b"POST /api/v1/contacts/import HTTP/1.1\r\nHost: fixture.invalid\r\nContent-Length: 8388608\r\nContent-Type: application/octet-stream\r\n\r\n")
s.sendall(b"x" * (4 * 1024 * 1024))
print("FOUR_MIB_SENT", flush=True)
time.sleep(10)
s.close()
' >"$work/sender.log" 2>&1 &
sender=$!
seen=0
for i in $(seq 1 8); do
  if find "$work/proxy-tmp" -type f -print -quit | grep -q .; then seen=1; break; fi
  sleep 1
done
echo "TEMP_FILE_OBSERVED_DURING_INCOMPLETE_UPLOAD=$seen"
sleep 12
wait "$sender" || { cat "$work/sender.log"; exit 1; }
cat "$work/sender.log"
grep -qx FOUR_MIB_SENT "$work/sender.log"
if find "$work/proxy-tmp" -mindepth 1 -print -quit | grep -q .; then
  echo 'Temporary proxy data remained after disconnect' >&2
  exit 1
fi
echo TEMP_DIRECTORY_EMPTY_AFTER_DISCONNECT
rm "$work/sender.log"
docker run --rm --network "$net" -e PYTHONPATH=/app -e TEST_CONTACT_PROXY=1 \
  -v "$root/backend/tests:/app/tests:ro" -v "$root/backend/pyproject.toml:/app/pyproject.toml:ro" \
  --entrypoint python "$api_image" -m pytest -q -p no:cacheprovider tests/test_contact_upload_proxy.py
echo CONTACT_PROXY_LIMIT_FIXTURE_OK
