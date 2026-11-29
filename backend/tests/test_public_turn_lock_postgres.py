"""Public conversation locks on isolated PostgreSQL."""
import asyncio
import os
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.public_chat import _public_turn_guard

URL = os.getenv("TEST_WEB_CONTACT_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable PostgreSQL")


@pytest.mark.asyncio
async def test_public_turn_lock_excludes_same_session_and_releases_after_error():
    if not make_url(URL).database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture PostgreSQL")
    engine = create_async_engine(URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    first, other = SimpleNamespace(id=uuid.uuid4()), SimpleNamespace(id=uuid.uuid4())
    try:
        with patch("app.api.v1.public_chat.get_session_factory", return_value=factory):
            async with _public_turn_guard(first, "session"):
                with pytest.raises(HTTPException) as exc:
                    async with _public_turn_guard(first, "session"):
                        pytest.fail("concurrent turn admitted")
                assert exc.value.status_code == 409
                async with _public_turn_guard(other, "session"):
                    pass
                async with _public_turn_guard(first, "other"):
                    pass
            with pytest.raises(RuntimeError):
                async with _public_turn_guard(first, "session"):
                    raise RuntimeError("fixture")
            async with _public_turn_guard(first, "session"):
                pass
    finally:
        await engine.dispose()
