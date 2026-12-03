"""Exercise the real deactivation body with concurrent synthetic PostgreSQL rows.

The schema, token validation and HTTP routing are fixtures. Run only against
an explicitly supplied disposable database, never a production connection.
"""

import ast
import asyncio
import importlib.util
import os
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

URL = os.environ.get("CODEX_DISPOSABLE_ADMIN_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="Disposable PostgreSQL URL not provided")
ROOT = Path(__file__).parents[1] / "app"


def test_concurrent_move_is_checked_again_under_postgres_lock():
    from sqlalchemy import Boolean, Uuid, select, update
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

    class Base(DeclarativeBase):
        pass

    class Admin(Base):
        __tablename__ = "fixture_admin_scope"
        id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
        tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
        is_active: Mapped[bool] = mapped_column(Boolean, nullable=False)

    class NotFoundError(Exception):
        pass

    spec = importlib.util.spec_from_file_location("target_scope", ROOT / "services/auth/admin_target_scope.py")
    scope = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scope)
    tree = ast.parse((ROOT / "api/v1/admins.py").read_text(encoding="utf-8"))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
                 and node.name in {"deactivate_admin", "_get_admin_in_tenant", "_assert_admin_target"}]
    assert len(functions) == 3
    for node in functions:
        node.decorator_list = []
        node.returns = None
        if node.name == "deactivate_admin":
            node.args.defaults = []
        for arg in node.args.args:
            arg.annotation = None
    executable = ast.fix_missing_locations(ast.Module(body=functions, type_ignores=[]))
    original_source = subprocess.check_output(
        ["git", "show", "792c315841197fbe1ca03ef276ee2e148d268288:backend/app/api/v1/admins.py"],
        cwd=ROOT.parents[1], text=True, encoding="utf-8",
    )

    async def scenario():
        engine = create_async_engine(URL, pool_size=3, max_overflow=0)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            namespace = {
                "get_session_factory": lambda: factory,
                "select": select, "Admin": Admin,
                "admin_target_matches": scope.admin_target_matches,
                "ResourceNotFoundError": lambda *args, **kwargs: NotFoundError(),
                "ValidationError": ValueError,
                "Response": lambda **kwargs: kwargs,
                "logger": MagicMock(),
            }
            exec(compile(executable, "postgres_admin_fixture", "exec"), namespace)
            original_get = namespace["_get_admin_in_tenant"]
            tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
            for role, expectation in (("admin_tenant", None), ("super_admin", tenant_a)):
                target_id = uuid.uuid4()
                async with factory() as seed, seed.begin():
                    seed.add(Admin(id=target_id, tenant_id=tenant_a, is_active=True))
                read_done, continue_request = asyncio.Event(), asyncio.Event()

                async def delayed_get(session, admin_id, caller, *, _read_done=read_done, _continue=continue_request):
                    result = await original_get(session, admin_id, caller)
                    _read_done.set()
                    await asyncio.wait_for(_continue.wait(), timeout=10)
                    return result

                namespace["_get_admin_in_tenant"] = delayed_get
                caller = SimpleNamespace(sub=str(uuid.uuid4()), role=role, tenant_id=str(tenant_a))
                task = asyncio.create_task(namespace["deactivate_admin"](target_id, caller, expectation))
                try:
                    await asyncio.wait_for(read_done.wait(), timeout=10)
                    async with factory() as other, other.begin():
                        await other.execute(update(Admin).where(Admin.id == target_id).values(tenant_id=tenant_b))
                    continue_request.set()
                    with pytest.raises(NotFoundError):
                        await asyncio.wait_for(task, timeout=10)
                    async with factory() as check:
                        target = (await check.execute(select(Admin).where(Admin.id == target_id))).scalar_one()
                        assert target.tenant_id == tenant_b and target.is_active is True
                finally:
                    continue_request.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

            stable_id = uuid.uuid4()
            async with factory() as seed, seed.begin():
                seed.add(Admin(id=stable_id, tenant_id=tenant_a, is_active=True))
            namespace["_get_admin_in_tenant"] = original_get
            caller = SimpleNamespace(sub=str(uuid.uuid4()), role="admin_tenant", tenant_id=str(tenant_a))
            result = await namespace["deactivate_admin"](stable_id, caller, tenant_a)
            assert result["status_code"] == 204
            async with factory() as check:
                target = (await check.execute(select(Admin).where(Admin.id == stable_id))).scalar_one()
                assert target.is_active is False

            # Verify the same interleaving against the recorded pre-fix route.
            original_tree = ast.parse(original_source)
            original_functions = [
                node for node in original_tree.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
                and node.name in {"deactivate_admin", "_get_admin_in_tenant"}
            ]
            assert len(original_functions) == 2
            for node in original_functions:
                node.decorator_list = []
                node.returns = None
                node.args.defaults = []
                for arg in node.args.args:
                    arg.annotation = None
            original_namespace = dict(namespace)
            original_namespace["AdminRole"] = SimpleNamespace(super_admin=SimpleNamespace(value="super_admin"))
            exec(compile(ast.fix_missing_locations(ast.Module(body=original_functions, type_ignores=[])),
                         "old_postgres_admin_fixture", "exec"), original_namespace)
            old_get = original_namespace["_get_admin_in_tenant"]
            old_id = uuid.uuid4()
            async with factory() as seed, seed.begin():
                seed.add(Admin(id=old_id, tenant_id=tenant_a, is_active=True))
            old_read_done, old_continue = asyncio.Event(), asyncio.Event()

            async def old_delayed_get(session, admin_id, caller):
                result = await old_get(session, admin_id, caller)
                old_read_done.set()
                await asyncio.wait_for(old_continue.wait(), timeout=10)
                return result

            original_namespace["_get_admin_in_tenant"] = old_delayed_get
            caller = SimpleNamespace(sub=str(uuid.uuid4()), role="admin_tenant", tenant_id=str(tenant_a))
            old_task = asyncio.create_task(original_namespace["deactivate_admin"](old_id, caller))
            try:
                await asyncio.wait_for(old_read_done.wait(), timeout=10)
                async with factory() as other, other.begin():
                    await other.execute(update(Admin).where(Admin.id == old_id).values(tenant_id=tenant_b))
                old_continue.set()
                assert (await asyncio.wait_for(old_task, timeout=10))["status_code"] == 204
                async with factory() as check:
                    target = (await check.execute(select(Admin).where(Admin.id == old_id))).scalar_one()
                    assert target.tenant_id == tenant_b and target.is_active is False
            finally:
                old_continue.set()
                if not old_task.done():
                    old_task.cancel()
                await asyncio.gather(old_task, return_exceptions=True)
        finally:
            await engine.dispose()

    asyncio.run(scenario())
