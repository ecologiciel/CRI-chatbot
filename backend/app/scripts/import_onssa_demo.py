"""Provision the ONSSA tenant and optionally submit its reviewed corpus.

Bulk import is opt-in through ``DEMO_IMPORT_ONSSA_CORPUS=true``. By default the
tenant is provisioned without documents so an operator can use the back-office
upload and validation workflow. Credentials are read only from environment
variables and are never written to disk or printed.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sys
from datetime import date
from pathlib import Path

import httpx

DEFAULT_DISCLAIMER = (
    "Démonstration fondée sur des sources publiques ONSSA, sans validation par l'ONSSA. "
    "Vérifiez toujours les informations importantes auprès des canaux officiels."
)


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(f"{name} is required", file=sys.stderr)
        raise SystemExit(1)
    return value


def _existing_document_action(document: dict, review: dict) -> str:
    """Never infer approval or bypass source validation during bootstrap."""
    if not (
        review.get("state") == "recorded"
        and review.get("provider") == "gemini"
        and review.get("allow_embedding") is True
        and review.get("allow_generation") is True
    ):
        return "review"
    if document.get("status") == "pending_validation":
        return "validate"
    if document.get("status") in {"indexed", "pending", "indexing"}:
        return "skip"
    if document.get("status") == "error":
        return "reindex"
    return "review"


def _distinct_tenant_admin_password(super_password: str) -> str:
    value = _required("DEMO_TENANT_ADMIN_PASSWORD")
    if hmac.compare_digest(value.encode("utf-8"), super_password.encode("utf-8")):
        print("DEMO_TENANT_ADMIN_PASSWORD must differ from DEMO_ADMIN_PASSWORD", file=sys.stderr)
        raise SystemExit(1)
    return value


async def _request(client: httpx.AsyncClient, method: str, path: str, **kwargs) -> httpx.Response:
    response = await client.request(method, path, **kwargs)
    response.raise_for_status()
    return response


async def _list_all(client: httpx.AsyncClient, path: str, headers: dict, params: dict | None = None) -> list:
    """Collect a complete listing or stop when concurrent changes make it unclear."""
    collected = []
    seen_ids = set()
    expected_total = None
    page = 1
    while True:
        response = await _request(client, "GET", path, headers=headers,
                                  params={**(params or {}), "page": page, "page_size": 100})
        data = response.json()
        items, total = data["items"], data["total"]
        if not isinstance(total, int) or isinstance(total, bool) or total < 0:
            raise ValueError("Invalid listing count")
        if expected_total is None:
            expected_total = total
        elif total != expected_total:
            raise ValueError("Listing changed during bootstrap; retry after changes finish")
        for item in items:
            if item["id"] in seen_ids:
                raise ValueError("Duplicate listing ID; resolve before bootstrap")
            seen_ids.add(item["id"])
            collected.append(item)
        if len(seen_ids) == expected_total:
            return collected
        if not items or len(seen_ids) > expected_total:
            raise ValueError("Incomplete listing; retry bootstrap")
        page += 1


async def _existing_documents(client: httpx.AsyncClient, headers: dict) -> dict:
    documents = {}
    for item in await _list_all(client, "/api/v1/kb/documents", headers):
        if item["title"] in documents:
            raise ValueError("Duplicate document title; resolve before bootstrap")
        documents[item["title"]] = item
    return documents


def _collection_date(document_path: Path) -> str:
    """Return the provenance date written by the controlled collector."""
    for line in document_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("- Collecté le : "):
            collected_at = line.removeprefix("- Collecté le : ").strip()
            date.fromisoformat(collected_at)
            return collected_at
    raise ValueError(f"Collection date missing from {document_path}")


def _import_corpus_enabled() -> bool:
    """Return whether a deployment explicitly opted into bulk corpus seeding."""
    return os.environ.get("DEMO_IMPORT_ONSSA_CORPUS", "false").strip().lower() in {
        "1",
        "true",
        "yes",
    }


async def main() -> int:
    base_url = os.environ.get("DEMO_API_URL", "http://backend:8000").rstrip("/")
    corpus_dir = Path(os.environ.get("DEMO_CORPUS_DIR", "/app/onssa-corpus"))
    email = _required("DEMO_ADMIN_EMAIL")
    password = _required("DEMO_ADMIN_PASSWORD")
    manifest_path = corpus_dir / "manifest.json"
    if not manifest_path.is_file():
        print(f"Missing manifest: {manifest_path}", file=sys.stderr)
        return 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    async with httpx.AsyncClient(base_url=base_url, timeout=60) as client:
        login = await _request(
            client,
            "POST",
            "/api/v1/auth/login",
            json={"email": email, "password": password},
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        tenants = await _list_all(client, "/api/v1/tenants/", headers)
        onssa = next((item for item in tenants if item["slug"] == "onssa"), None)
        if onssa is None:
            # Refuse before creating an institution we cannot safely bootstrap.
            _distinct_tenant_admin_password(password)
            tenant_response = await _request(
                client,
                "POST",
                "/api/v1/tenants/",
                headers=headers,
                json={
                    "name": "ONSSA",
                    "slug": "onssa",
                    "region": "National",
                    "accent_color": "hsl(160 84% 25%)",
                    "is_demo": False,
                    "conversation_retention_days": 90,
                    "public_config": {
                        "web_enabled": False,
                        "disclaimer": DEFAULT_DISCLAIMER,
                    },
                },
            )
            onssa = tenant_response.json()
            print("Provisioned ONSSA operational tenant")
        else:
            print("ONSSA tenant already exists")

        tenant_admin_email = os.environ.get(
            "DEMO_TENANT_ADMIN_EMAIL", "onssa.admin@ecologiciel.com"
        )
        tenant_admins = await _list_all(client, "/api/v1/auth/admins", headers, {"tenant_id": onssa["id"]})
        create_admin = not any(item["email"].casefold() == tenant_admin_email.casefold() for item in tenant_admins)
        tenant_admin_password = _distinct_tenant_admin_password(password) if create_admin else None

        public_config = {
            **onssa.get("public_config", {}),
            "disclaimer": DEFAULT_DISCLAIMER,
        }
        tenant_update = await _request(
            client,
            "PATCH",
            f"/api/v1/tenants/{onssa['id']}",
            headers=headers,
            json={
                "name": "ONSSA",
                "is_demo": False,
                "conversation_retention_days": 90,
                "public_config": public_config,
            },
        )
        onssa = tenant_update.json()

        if create_admin:
            await _request(
                client,
                "POST",
                "/api/v1/auth/admins",
                headers=headers,
                json={
                    "email": tenant_admin_email,
                    "password": tenant_admin_password,
                    "full_name": "Administrateur ONSSA",
                    "role": "admin_tenant",
                    "tenant_id": onssa["id"],
                },
            )
            print(f"Provisioned ONSSA tenant admin: {tenant_admin_email}")
        else:
            print("ONSSA tenant admin already exists")

        if not _import_corpus_enabled():
            print("ONSSA corpus import disabled; use the back-office to upload reviewed documents")
            return 0

        if os.environ.get("DEMO_AUTHORIZE_EXTERNAL_AI", "").strip().lower() not in {"1", "true", "yes"}:
            raise ValueError("Corpus import requires explicit DEMO_AUTHORIZE_EXTERNAL_AI=true authorization")

        titles = [source["title"] for source in manifest["sources"]]
        if len(titles) != len(set(titles)):
            raise ValueError("Duplicate source titles in manifest; resolve before bootstrap")
        tenant_headers = {**headers, "X-Tenant-ID": onssa["id"]}
        existing_documents = await _existing_documents(client, tenant_headers)

        for source in manifest["sources"]:
            existing = existing_documents.get(source["title"])
            if existing is not None:
                review = await _request(
                    client, "GET", f"/api/v1/kb/documents/{existing['id']}/ai-review",
                    headers=tenant_headers,
                )
                action = _existing_document_action(existing, review.json())
                if action == "review":
                    print(f"Document requires human review before reindexing: {source['title']}")
                    continue
                if action == "validate":
                    print(f"Document requires source validation: {source['title']}")
                elif action == "reindex":
                    await _request(
                        client,
                        "POST",
                        f"/api/v1/kb/documents/{existing['id']}/reindex",
                        headers=tenant_headers,
                    )
                    print(f"Requeued existing document: {source['title']}")
                elif action == "skip":
                    print(f"Skipped already indexed or queued document: {source['title']}")
                continue
            document_path = corpus_dir / "corpus" / f"{source['slug']}.md"
            if not document_path.is_file():
                print(f"Missing collected document: {document_path}", file=sys.stderr)
                return 1
            collected_at = _collection_date(document_path)
            version = f"collecte-{collected_at}"
            document_bytes = document_path.read_bytes()
            upload = await _request(
                client,
                "POST",
                "/api/v1/kb/documents",
                headers=tenant_headers,
                data={
                    "title": source["title"],
                    "category": source["category"],
                    "language": source["language"],
                    "source_url": source["url"],
                    "source_authority": manifest["source_authority"],
                    "source_reference": source["title"],
                    "source_version": version,
                },
                files={"file": (document_path.name, document_bytes, "text/markdown")},
            )
            document = upload.json()
            await _request(
                client,
                "POST",
                f"/api/v1/kb/documents/{document['id']}/validate",
                headers=tenant_headers,
                json={
                    "external_ai_authorized": True,
                    "reviewed_file_sha256": hashlib.sha256(document_bytes).hexdigest(),
                    "source_authority": manifest["source_authority"],
                    "source_reference": source["title"],
                    "source_version": version,
                    "source_url": source["url"],
                },
            )
            print(f"Submitted for ingestion: {source['title']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
