"""The staged atomic session cannot be invalidated without its token."""

from types import SimpleNamespace

import pytest

from app.services.dossier.otp_atomic import AtomicDossierOTPService


@pytest.mark.asyncio
async def test_atomic_session_refuses_legacy_unconditional_invalidation():
    service = AtomicDossierOTPService()
    with pytest.raises(RuntimeError, match="requires the expected token"):
        await service.invalidate_session("+212600000001", SimpleNamespace(slug="fixture"))
