"""Run the actual endpoint body with a simulated lock and ownership race.

The database, token validation, FastAPI routing and row locking are simulated.
"""

import ast
import asyncio
import importlib.util
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).parents[1] / "app"
spec = importlib.util.spec_from_file_location("scope_fixture", ROOT / "services/auth/admin_target_scope.py")
scope = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scope)


class NotFoundError(Exception):
    pass


class Session:
    def __init__(self, target, move_to):
        self.target, self.move_to, self.commits = target, move_to, 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def refresh(self, target, *, with_for_update):
        assert with_for_update is True
        if self.move_to is not None:
            target.tenant_id = self.move_to

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1


def endpoint(session, target):
    tree = ast.parse((ROOT / "api/v1/admins.py").read_text(encoding="utf-8"))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
                 and node.name in {"deactivate_admin", "_assert_admin_target"}]
    assert len(functions) == 2
    for node in functions:
        node.decorator_list = []
        node.returns = None
        node.args.defaults = []
        for arg in node.args.args:
            arg.annotation = None
    executable = ast.fix_missing_locations(ast.Module(body=functions, type_ignores=[]))

    async def get_target(*_args):
        return target

    namespace = {
        "get_session_factory": lambda: lambda: session,
        "_get_admin_in_tenant": get_target,
        "admin_target_matches": scope.admin_target_matches,
        "ResourceNotFoundError": lambda *args, **kwargs: NotFoundError(),
        "ValidationError": ValueError,
        "Response": lambda **kwargs: kwargs,
        "logger": MagicMock(),
    }
    exec(compile(executable, "isolated_admin_endpoint", "exec"), namespace)
    return namespace["deactivate_admin"]


@pytest.mark.parametrize("role", ["admin_tenant", "super_admin"])
def test_ownership_change_under_lock_prevents_deactivation(role):
    tenant_a, tenant_b, admin_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    target = SimpleNamespace(tenant_id=tenant_a, is_active=True)
    session = Session(target, tenant_b)
    caller = SimpleNamespace(sub=str(uuid.uuid4()), role=role, tenant_id=str(tenant_a))
    with pytest.raises(NotFoundError):
        asyncio.run(endpoint(session, target)(admin_id, caller, tenant_a))
    assert target.is_active is True and session.commits == 0


def test_stable_matching_target_is_deactivated():
    tenant_a, admin_id = uuid.uuid4(), uuid.uuid4()
    target = SimpleNamespace(tenant_id=tenant_a, is_active=True)
    session = Session(target, None)
    caller = SimpleNamespace(sub=str(uuid.uuid4()), role="admin_tenant", tenant_id=str(tenant_a))
    result = asyncio.run(endpoint(session, target)(admin_id, caller, tenant_a))
    assert target.is_active is False and session.commits == 1 and result["status_code"] == 204
