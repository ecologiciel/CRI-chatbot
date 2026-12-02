"""Exercise bootstrap HTTP decisions using synthetic content and an in-memory server."""
import hashlib
import json

import httpx
import pytest

from app.scripts import import_onssa_demo as bootstrap


@pytest.mark.asyncio
async def test_bootstrap_checks_existing_grants_and_uploads_reviewed_bytes(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    document_bytes = "- Collecté le : 2026-01-02\nFiche fictive.\n".encode()
    (corpus / "nouveau.md").write_bytes(document_bytes)
    sources = [
        {"title": title, "slug": slug, "category": "fiche", "language": "fr", "url": "https://example.invalid/fiche"}
        for title, slug in [("Partiel", "partiel"), ("Complet", "complet"), ("Indexé", "indexe"), ("Nouveau", "nouveau")]
    ]
    (tmp_path / "manifest.json").write_text(json.dumps({"source_authority": "Fixture", "sources": sources}), encoding="utf-8")
    for key, value in {
        "DEMO_ADMIN_EMAIL": "admin@example.invalid", "DEMO_ADMIN_PASSWORD": "fixture-password",
        "DEMO_TENANT_ADMIN_EMAIL": "tenant@example.invalid", "DEMO_CORPUS_DIR": str(tmp_path),
        "DEMO_IMPORT_ONSSA_CORPUS": "true", "DEMO_AUTHORIZE_EXTERNAL_AI": "true",
    }.items():
        monkeypatch.setenv(key, value)

    calls = []
    existing = [
        {"id": "partial", "title": "Partiel", "status": "error"},
        {"id": "full", "title": "Complet", "status": "error"},
        {"id": "indexed", "title": "Indexé", "status": "indexed"},
    ]
    tenant = {"id": "tenant-a", "slug": "onssa", "public_config": {"existing_option": True}}

    def handler(request):
        body = request.read()
        path = request.url.path
        calls.append((request.method, path, body))
        if path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "fixture"})
        if path == "/api/v1/tenants/":
            fillers = [{"id": f"other-{i}", "slug": f"other-{i}"} for i in range(100)]
            items = fillers if request.url.params["page"] == "1" else [tenant]
            return httpx.Response(200, json={"items": items, "total": 101})
        if path == "/api/v1/tenants/tenant-a":
            assert json.loads(body)["public_config"]["existing_option"] is True
            return httpx.Response(200, json=tenant)
        if path == "/api/v1/auth/admins":
            assert request.url.params["tenant_id"] == "tenant-a"
            fillers = [{"id": f"other-admin-{i}", "email": f"other-{i}@example.com"} for i in range(100)]
            items = fillers if request.url.params["page"] == "1" else [{"id": "admin", "email": "TENANT@example.invalid"}]
            return httpx.Response(200, json={"items": items, "total": 101})
        if path == "/api/v1/kb/documents" and request.method == "GET":
            return httpx.Response(200, json={"items": existing, "total": len(existing)})
        if path.endswith("/ai-review"):
            return httpx.Response(200, json={"state": "recorded", "provider": "gemini", "allow_embedding": True,
                                            "allow_generation": "/partial/" not in path})
        if path == "/api/v1/kb/documents/full/reindex":
            return httpx.Response(202, json={})
        if path == "/api/v1/kb/documents" and request.method == "POST":
            assert document_bytes in body
            return httpx.Response(202, json={"id": "new"})
        if path == "/api/v1/kb/documents/new/validate":
            evidence = json.loads(body)
            assert evidence["external_ai_authorized"] is True
            assert evidence["reviewed_file_sha256"] == hashlib.sha256(document_bytes).hexdigest()
            return httpx.Response(202, json={})
        raise AssertionError(f"unexpected request: {request.method} {path}")

    actual_client = httpx.AsyncClient
    monkeypatch.setattr(bootstrap.httpx, "AsyncClient", lambda **kwargs: actual_client(transport=httpx.MockTransport(handler), **kwargs))
    assert await bootstrap.main() == 0
    mutations = [(method, path) for method, path, _ in calls if method == "POST"]
    assert ("POST", "/api/v1/kb/documents/full/reindex") in mutations
    assert ("POST", "/api/v1/kb/documents/partial/reindex") not in mutations
    assert ("POST", "/api/v1/kb/documents/indexed/reindex") not in mutations
    assert ("POST", "/api/v1/kb/documents/new/validate") in mutations


@pytest.mark.asyncio
async def test_no_bulk_import_without_explicit_authorization(tmp_path, monkeypatch):
    (tmp_path / "manifest.json").write_text('{"sources": []}', encoding="utf-8")
    for key, value in {"DEMO_ADMIN_EMAIL": "fixture", "DEMO_ADMIN_PASSWORD": "fixture", "DEMO_CORPUS_DIR": str(tmp_path),
                       "DEMO_IMPORT_ONSSA_CORPUS": "true", "DEMO_AUTHORIZE_EXTERNAL_AI": "false"}.items():
        monkeypatch.setenv(key, value)
    tenant = {"id": "tenant-a", "slug": "onssa", "public_config": {}}
    paths = []
    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "fixture"})
        if request.url.path == "/api/v1/tenants/":
            return httpx.Response(200, json={"items": [tenant], "total": 1})
        if request.url.path == "/api/v1/tenants/tenant-a":
            return httpx.Response(200, json=tenant)
        if request.url.path == "/api/v1/auth/admins":
            return httpx.Response(200, json={"items": [{"id": "admin", "email": "onssa.admin@ecologiciel.com"}], "total": 1})
        raise AssertionError(request.url.path)
    actual_client = httpx.AsyncClient
    monkeypatch.setattr(bootstrap.httpx, "AsyncClient", lambda **kwargs: actual_client(transport=httpx.MockTransport(handler), **kwargs))
    with pytest.raises(ValueError, match="explicit"):
        await bootstrap.main()
    assert not any(path.startswith("/api/v1/kb/") for path in paths)


@pytest.mark.asyncio
async def test_existing_document_listing_follows_all_pages():
    documents = [{"id": str(i), "title": f"Document {i}"} for i in range(101)]
    def handler(request):
        page = int(request.url.params["page"])
        return httpx.Response(200, json={"items": documents[(page - 1) * 100:page * 100], "total": 101})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://fixture") as client:
        result = await bootstrap._existing_documents(client, {})
    assert len(result) == 101
    assert result["Document 100"]["id"] == "100"


@pytest.mark.asyncio
@pytest.mark.parametrize("pages", [
    [{"items": [{"id": "1", "title": "Même titre"}, {"id": "2", "title": "Même titre"}], "total": 2}],
    [{"items": [{"id": "1", "title": "A"}], "total": 2}, {"items": [], "total": 2}],
    [{"items": [{"id": "1", "title": "A"}], "total": 2}, {"items": [{"id": "2", "title": "B"}], "total": 3}],
])
async def test_ambiguous_or_changing_listing_fails_closed(pages):
    def handler(request):
        page = int(request.url.params["page"])
        return httpx.Response(200, json=pages[page - 1])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://fixture") as client:
        with pytest.raises(ValueError):
            await bootstrap._existing_documents(client, {})
