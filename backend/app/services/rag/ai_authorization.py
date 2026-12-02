"""Content-bound authorization primitives for an external AI provider.

These helpers do not grant permission by themselves. Callers must persist an
explicit review atomically and enforce it at every external-data boundary.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from dataclasses import dataclass
from datetime import datetime

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_PURPOSES = frozenset({"embedding", "generation"})


@dataclass(frozen=True)
class DocumentAIGrant:
    """A review of exact original bytes for one tenant, document and provider."""

    tenant_id: uuid.UUID
    document_id: uuid.UUID
    reviewed_by: uuid.UUID
    reviewed_at: datetime
    file_sha256: str
    provider: str
    purposes: frozenset[str]
    revoked_at: datetime | None = None

    def __post_init__(self) -> None:
        if not all(isinstance(value, uuid.UUID) for value in (self.tenant_id, self.document_id, self.reviewed_by)):
            raise ValueError("Identifiants invalides")
        if not isinstance(self.reviewed_at, datetime) or self.reviewed_at.tzinfo is None or self.reviewed_at.utcoffset() is None:
            raise ValueError("Date de validation sans fuseau horaire")
        if self.revoked_at is not None and (not isinstance(self.revoked_at, datetime) or self.revoked_at.tzinfo is None or self.revoked_at.utcoffset() is None):
            raise ValueError("Date de révocation sans fuseau horaire")
        if not isinstance(self.file_sha256, str) or not _SHA256.fullmatch(self.file_sha256):
            raise ValueError("Empreinte SHA-256 invalide")
        if not isinstance(self.provider, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", self.provider):
            raise ValueError("Fournisseur invalide")
        if not isinstance(self.purposes, frozenset) or not self.purposes or not self.purposes <= _PURPOSES:
            raise ValueError("Finalité invalide")

    def permits(
        self, *, tenant_id: uuid.UUID, document_id: uuid.UUID, provider: str,
        purpose: str, file_bytes: bytes,
    ) -> bool:
        """Fail closed on mismatch or revocation; never log the document bytes."""
        if (
            self.revoked_at is not None
            or tenant_id != self.tenant_id
            or document_id != self.document_id
            or provider != self.provider
            or not isinstance(purpose, str)
            or purpose not in self.purposes
            or not isinstance(file_bytes, bytes)
        ):
            return False
        return hmac.compare_digest(self.file_sha256, hashlib.sha256(file_bytes).hexdigest())
