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
docker run -d --name "$api" --network "$net" --network-alias fixture-api --no-healthcheck \
  --label "codex.fixture=$net" \
  --label traefik.enable=true \
  --label 'traefik.http.routers.fixture-api.rule=Host(`fixture.invalid`) && PathPrefix(`/api`)' \
  --label traefik.http.routers.fixture-api.priority=30 \
  --label traefik.http.routers.fixture-api.entrypoints=web \
  --label traefik.http.routers.fixture-api.middlewares=proxy-proof \
  --label traefik.http.routers.fixture-api.service=fixture-api \
  --label 'traefik.http.routers.fixture-import.rule=Host(`fixture.invalid`) && Path(`/api/v1/contacts/import`)' \
  --label traefik.http.routers.fixture-import.priority=40 \
  --label traefik.http.routers.fixture-import.entrypoints=web \
  --label traefik.http.routers.fixture-import.middlewares=upload-concurrency,proxy-proof,upload-limit \
  --label traefik.http.routers.fixture-import.service=fixture-api \
  --label traefik.http.middlewares.proxy-proof.headers.customrequestheaders.X-Internal-Client-IP-Proof=fixture-proof \
  --label traefik.http.middlewares.upload-concurrency.inflightreq.amount=4 \
  --label traefik.http.middlewares.upload-concurrency.inflightreq.sourcecriterion.requesthost=true \
  --label traefik.http.middlewares.upload-limit.buffering.maxRequestBodyBytes=10551296 \
  --label traefik.http.middlewares.upload-limit.buffering.memRequestBodyBytes=1048576 \
  --label traefik.http.services.fixture-api.loadbalancer.server.port=8000 \
  -e PYTHONPATH=/app -v "$root/backend/tests:/app/tests:ro" --entrypoint python "$api_image" \
  -m uvicorn tests.test_contact_upload_limit:fixture_app --factory --host 0.0.0.0 --port 8000 >/dev/null
docker run -d --name "$proxy" --network "$net" --network-alias fixture-proxy \
  -v "$work/proxy-tmp:/tmp" -e TMPDIR=/tmp \
  -v /var/run/docker.sock:/var/run/docker.sock:ro traefik:v3.7.20 \
  --entrypoints.web.address=:8080 --providers.docker=true --providers.docker.exposedbydefault=false \
  '--providers.docker.constraints=Label(`codex.fixture`,`'"$net"'`)' \
  "--providers.docker.network=$net" >/dev/null
ready=0
for i in $(seq 1 40); do
  if docker exec "$api" python -c 'import urllib.request;urllib.request.urlopen("http://127.0.0.1:8000/openapi.json",timeout=2)' >/dev/null 2>&1; then ready=1; break; fi
  sleep 1
done
[[ "$ready" == 1 ]]
ready=0
for i in $(seq 1 40); do
  if docker exec "$api" python -c 'import http.client;c=http.client.HTTPConnection("fixture-proxy",8080,timeout=2);c.request("GET","/api/v1/contacts/import",headers={"Host":"fixture.invalid"});assert c.getresponse().status==405' >/dev/null 2>&1; then ready=1; break; fi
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
proxy_pid=$(docker inspect --format '{{.State.Pid}}' "$proxy")
[[ "$proxy_pid" =~ ^[1-9][0-9]*$ ]]
open_buffer_size() {
  local fd target size
  for fd in /proc/"$proxy_pid"/fd/*; do
    target=$(readlink "$fd" 2>/dev/null || true)
    case "$target" in
      *temp-multibuf-*' (deleted)')
        size=$(stat -Lc '%s' "$fd" 2>/dev/null || echo 0)
        if [[ "$size" =~ ^[0-9]+$ ]] && (( size > 0 )); then echo "$size"; return 0; fi
        ;;
    esac
  done
  return 1
}
seen=0
for i in $(seq 1 8); do
  size=$(open_buffer_size || true)
  if [[ -n "$size" ]]; then seen=1; echo "OPEN_UNLINKED_BUFFER_BYTES=$size"; break; fi
  sleep 1
done
[[ "$seen" == 1 ]] || { echo 'No written temporary buffer observed' >&2; exit 1; }
sleep 12
wait "$sender" || { cat "$work/sender.log"; exit 1; }
cat "$work/sender.log"
grep -qx FOUR_MIB_SENT "$work/sender.log"
[[ -z "$(open_buffer_size || true)" ]] || { echo 'Open proxy buffer remained after disconnect' >&2; exit 1; }
echo OPEN_UNLINKED_BUFFER_CLOSED_AFTER_DISCONNECT
docker exec "$api" python -c '
import http.client
c = http.client.HTTPConnection("fixture-proxy", 8080, timeout=5)
c.request("POST", "/api/v1/contacts/import", body=b"", headers={"Host":"fixture.invalid"})
r = c.getresponse()
assert r.status == 422, f"expected request to reach fixture API, got {r.status}"
print("IMPORT_SLOT_RELEASED_AFTER_DISCONNECT")
'
if find "$work/proxy-tmp" -mindepth 1 -print -quit | grep -q .; then
  echo 'Temporary proxy data remained after disconnect' >&2
  exit 1
fi
echo TEMP_DIRECTORY_EMPTY_AFTER_DISCONNECT
rm "$work/sender.log"
docker run --rm --network "$net" -e PYTHONPATH=/app -e TEST_CONTACT_PROXY=1 \
  -v "$root/backend/tests:/app/tests:ro" -v "$root/backend/pyproject.toml:/app/pyproject.toml:ro" \
  --entrypoint python "$api_image" -m pytest -q -p no:cacheprovider tests/test_contact_upload_proxy.py
senders=()
for i in 1 2 3 4; do
  docker exec "$api" python -c '
import socket, time
s = socket.create_connection(("fixture-proxy", 8080), timeout=10)
s.sendall(b"POST /api/v1/contacts/import HTTP/1.1\r\nHost: fixture.invalid\r\nContent-Length: 8388608\r\nContent-Type: application/octet-stream\r\n\r\n")
s.sendall(b"x" * (4 * 1024 * 1024))
print("SENT", flush=True)
time.sleep(12)
s.close()
' >"$work/sender-$i.log" 2>&1 &
  senders+=("$!")
done
buffer_count() {
  local fd target size count=0
  for fd in /proc/"$proxy_pid"/fd/*; do
    target=$(readlink "$fd" 2>/dev/null || true)
    case "$target" in
      *temp-multibuf-*' (deleted)')
        size=$(stat -Lc '%s' "$fd" 2>/dev/null || echo 0)
        if [[ "$size" =~ ^[0-9]+$ ]] && (( size > 0 )); then count=$((count + 1)); fi
        ;;
    esac
  done
  echo "$count"
}
count=0
for i in $(seq 1 10); do
  count=$(buffer_count)
  sent=0
  for n in 1 2 3 4; do if grep -qx SENT "$work/sender-$n.log"; then sent=$((sent + 1)); fi; done
  (( count >= 4 && sent == 4 )) && break
  sleep 1
done
echo "CONCURRENT_OPEN_BUFFERS=$count"
(( count >= 4 && sent == 4 )) || { echo 'Four concurrent buffers and completed sends were not observed' >&2; exit 1; }
docker exec "$api" python -c '
import http.client
c = http.client.HTTPConnection("fixture-proxy", 8080, timeout=5)
c.request("POST", "/api/v1/contacts/import", body=b"", headers={"Host":"fixture.invalid"})
r = c.getresponse()
assert r.status == 429, f"expected 429, got {r.status}"
print("FIFTH_CONCURRENT_IMPORT_REJECTED_429")
'
case "$proxy" in contact-proxy-*-proxy) ;; *) echo 'Unexpected proxy name' >&2; exit 1;; esac
docker kill --signal KILL "$proxy" >/dev/null
[[ "$(docker inspect -f '{{.State.Running}}' "$proxy")" == false ]]
[[ "$(buffer_count)" == 0 ]] || { echo 'Buffer remained after proxy termination' >&2; exit 1; }
for i in 1 2 3 4; do
  wait "${senders[$((i-1))]}" || { cat "$work/sender-$i.log"; exit 1; }
  grep -qx SENT "$work/sender-$i.log"
  rm "$work/sender-$i.log"
done
if find "$work/proxy-tmp" -mindepth 1 -print -quit | grep -q .; then
  echo 'Temporary proxy data remained after termination' >&2
  exit 1
fi
echo PROXY_TERMINATION_CLOSED_FOUR_BUFFERS
echo CONTACT_PROXY_LIMIT_FIXTURE_OK
