"""The bootstrap never silently reuses its super-admin password."""
import json

import httpx
import pytest

from app.scripts import import_onssa_demo as bootstrap


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["missing", "same", "different", "existing", "new_missing", "new_same", "new_different"])
async def test_tenant_admin_requires_distinct_secret_when_created(state, monkeypatch, tmp_path, capsys):
    calls = []
    super_password = "synthetic-super-secret"
    tenant_password = "synthetic-tenant-secret"
    monkeypatch.setenv("DEMO_ADMIN_EMAIL", "fixture-super@example.invalid")
    monkeypatch.setenv("DEMO_ADMIN_PASSWORD", super_password)
    monkeypatch.setenv("DEMO_TENANT_ADMIN_EMAIL", "fixture-tenant@example.invalid")
    monkeypatch.setenv("DEMO_CORPUS_DIR", str(tmp_path))
    monkeypatch.setenv("DEMO_IMPORT_ONSSA_CORPUS", "false")
    monkeypatch.delenv("DEMO_TENANT_ADMIN_PASSWORD", raising=False)
    if state in ("same", "different", "new_same", "new_different"):
        monkeypatch.setenv("DEMO_TENANT_ADMIN_PASSWORD", super_password if state in ("same", "new_same") else tenant_password)
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")

    def handler(request):
        path = request.url.path
        calls.append((request.method, path))
        if path.endswith("/auth/login"):
            return httpx.Response(200, json={"access_token": "fixture-token"})
        if path.endswith("/tenants/") and request.method == "POST":
            return httpx.Response(201, json={"slug": "onssa", "id": "fixture-id", "public_config": {}})
        if path.endswith("/tenants/") and request.method == "GET":
            items = [] if state.startswith("new_") else [{"slug": "onssa", "id": "fixture-id", "public_config": {}}]
            return httpx.Response(200, json={"items": items, "total": len(items)})
        if path.endswith("/tenants/fixture-id"):
            return httpx.Response(200, json={"id": "fixture-id", "public_config": {}})
        if path.endswith("/auth/admins") and request.method == "GET":
            items = [{"id": "fixture-admin", "email": "fixture-tenant@example.invalid"}] if state == "existing" else []
            return httpx.Response(200, json={"items": items, "total": len(items)})
        if path.endswith("/auth/admins") and request.method == "POST":
            assert json.loads(request.content)["password"] == tenant_password
            return httpx.Response(201, json={})
        raise AssertionError("Unexpected fixture request")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(bootstrap.httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    if state in ("missing", "same", "new_missing", "new_same"):
        with pytest.raises(SystemExit):
            await bootstrap.main()
    else:
        assert await bootstrap.main() == 0
    assert (("POST", "/api/v1/auth/admins") in calls) == (state in ("different", "new_different"))
    if state in ("missing", "same", "new_missing", "new_same"):
        assert ("POST", "/api/v1/tenants/") not in calls
        assert not any(method == "PATCH" and "/tenants/" in path for method, path in calls)
    captured = capsys.readouterr()
    assert super_password not in captured.out + captured.err
    assert tenant_password not in captured.out + captured.err
