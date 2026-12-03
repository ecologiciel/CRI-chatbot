"""Ownership helper tests with synthetic IDs and no database."""

import importlib.util
import uuid
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "admin_target_scope_fixture", Path(__file__).parents[1] / "app/services/auth/admin_target_scope.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
A = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
B = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")


@pytest.mark.parametrize(("target", "role", "caller", "expected", "allowed"), [
    (A, "admin_tenant", str(A), None, True),
    (B, "admin_tenant", str(A), None, False),
    (None, "admin_tenant", str(A), None, False),
    (A, "super_admin", None, None, True),
    (B, "super_admin", None, A, False),
    (A, "super_admin", None, A, True),
    (A, "admin_tenant", str(A), B, False),
])
def test_scope_and_expectation(target, role, caller, expected, allowed):
    assert module.admin_target_matches(target, role, caller, expected) is allowed
