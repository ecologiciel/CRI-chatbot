"""Stored imports must be read with a strict byte limit."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.dossier.import_intent import ImportStorageVerificationError, _read_stored_import


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks, limit, expected", [([b"ab", b"cd"], 4, b"abcd"), ([b"ab", b"cde"], 4, None)]
)
async def test_storage_reader_limits_bytes_and_releases_response(
    monkeypatch, chunks, limit, expected
):
    async def stream(_size):
        for chunk in chunks:
            yield chunk

    response = MagicMock()
    response.content.iter_chunked = stream
    response.release = MagicMock()
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    minio = MagicMock(get_object=AsyncMock(return_value=response))
    monkeypatch.setattr("app.services.dossier.import_intent.aiohttp.ClientSession", lambda: client)
    monkeypatch.setattr("app.services.dossier.import_intent.get_minio", lambda: minio)
    if expected is None:
        with pytest.raises(ImportStorageVerificationError):
            await _read_stored_import("fixture", "imports/manual/example.csv", limit=limit)
    else:
        assert (
            await _read_stored_import("fixture", "imports/manual/example.csv", limit=limit)
            == expected
        )
    response.release.assert_called_once()
