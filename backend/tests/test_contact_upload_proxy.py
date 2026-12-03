"""Synthetic HTTP/1.1 upload through isolated Traefik; no production endpoint."""
import ipaddress
import os
import socket

import httpx
import pytest

from app.core.contact_upload_limit import (
    CONTACT_IMPORT_PATH,
    MAX_CONTACT_IMPORT_BODY_BYTES,
    MAX_CONTACT_IMPORT_BYTES,
)

pytestmark = pytest.mark.skipif(os.getenv("TEST_CONTACT_PROXY") != "1", reason="requires isolated proxy fixture")


def _connect():
    host = "fixture-proxy"
    addresses = {item[4][0] for item in socket.getaddrinfo(host, 8080, type=socket.SOCK_STREAM)}
    if not addresses or any(not ipaddress.ip_address(address).is_private for address in addresses):
        raise RuntimeError("Refusing non-private proxy address")
    return socket.create_connection((host, 8080), timeout=15)


def _headers(sock):
    sock.settimeout(20)
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 65536:
        part = sock.recv(4096)
        if not part:
            break
        data += part
    return data


def test_declared_excess_is_refused_by_proxy_path_without_body():
    with _connect() as sock:
        sock.sendall((f"POST {CONTACT_IMPORT_PATH} HTTP/1.1\r\nHost: fixture.invalid\r\n"
                      f"Content-Length: {MAX_CONTACT_IMPORT_BODY_BYTES + 1}\r\n"
                      "Content-Type: multipart/form-data; boundary=fixture\r\nConnection: close\r\n\r\n").encode())
        assert _headers(sock).startswith(b"HTTP/1.1 413 ")


def test_chunked_excess_is_refused_by_proxy_path():
    with _connect() as sock:
        sock.sendall((f"POST {CONTACT_IMPORT_PATH} HTTP/1.1\r\nHost: fixture.invalid\r\n"
                      "Transfer-Encoding: chunked\r\nContent-Type: multipart/form-data; boundary=fixture\r\n"
                      "Connection: close\r\n\r\n").encode())
        prefix = b'--fixture\r\nContent-Disposition: form-data; name="file"; filename="fixture.csv"\r\n\r\n'
        sock.sendall(f"{len(prefix):x}\r\n".encode() + prefix + b"\r\n")
        block = b"x" * (1024 * 1024)
        for _ in range(11):
            sock.sendall(f"{len(block):x}\r\n".encode() + block + b"\r\n")
        assert _headers(sock).startswith(b"HTTP/1.1 413 ")


def test_allowed_boundary_file_survives_proxy():
    with _connect():
        pass
    with httpx.Client(trust_env=False, timeout=30) as client:
        response = client.post("http://fixture-proxy:8080" + CONTACT_IMPORT_PATH,
                               headers={"Host": "fixture.invalid", "X-Internal-Client-IP-Proof": "forged"},
                               files={"file": ("fixture.csv", b"x" * MAX_CONTACT_IMPORT_BYTES, "text/csv")})
    assert response.status_code == 200
    assert response.json()["size"] == MAX_CONTACT_IMPORT_BYTES
    assert response.json()["proxy_proof"] == "fixture-proof"


def test_other_api_route_retains_security_header_and_is_not_subject_to_import_limit():
    with httpx.Client(trust_env=False, timeout=30) as client:
        response = client.post("http://fixture-proxy:8080/api/fixture-other",
                               headers={"Host": "fixture.invalid", "X-Internal-Client-IP-Proof": "forged"},
                               content=b"x" * (MAX_CONTACT_IMPORT_BODY_BYTES + 1))
    assert response.status_code == 200
    assert response.json() == {"size": MAX_CONTACT_IMPORT_BODY_BYTES + 1, "proxy_proof": "fixture-proof"}


def test_wrong_host_does_not_match_either_route():
    with httpx.Client(trust_env=False, timeout=10) as client:
        response = client.post("http://fixture-proxy:8080" + CONTACT_IMPORT_PATH,
                               headers={"Host": "other.invalid"}, content=b"")
    assert response.status_code == 404
