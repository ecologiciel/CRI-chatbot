"""Check account ownership and optional expected tenant without side effects."""

from __future__ import annotations

import uuid


def admin_target_matches(
    target_tenant: uuid.UUID | None,
    caller_role: str,
    caller_tenant: str | None,
    expected_tenant: uuid.UUID | None,
) -> bool:
    """Super-admin access remains cross-tenant unless an expectation is supplied."""
    if caller_role != "super_admin" and (target_tenant is None or str(target_tenant) != caller_tenant):
        return False
    return expected_tenant is None or target_tenant == expected_tenant
