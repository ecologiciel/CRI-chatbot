"""Readiness checks over SQL/Qdrant data; no provider calls."""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from app.services.rag.publication_readiness import has_retrievable_vector


class Stream:
    def __init__(self, batches):
        self.batches = batches
        self.closed = False

    async def partitions(self, _size):
        for batch in self.batches:
            yield batch

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_skips_invalid_ids_and_uses_the_specified_collection():
    point = str(uuid.uuid4())
    doc = uuid.uuid4()
    stream = Stream([[(doc, "not-a-uuid"), (doc, point)]])
    session = SimpleNamespace(stream=AsyncMock(return_value=stream), scalar=AsyncMock(return_value=doc))
    qdrant = SimpleNamespace(retrieve=AsyncMock(return_value=[SimpleNamespace(id=point, vector=[0.1, 0.2])]))
    with patch("app.services.rag.publication_readiness._lock_document_ai", new_callable=AsyncMock) as lock:
        assert await has_retrievable_vector(session, qdrant, "kb_fixture", 2, SimpleNamespace(id=uuid.uuid4()))
        lock.assert_awaited_once()
    qdrant.retrieve.assert_awaited_once_with(collection_name="kb_fixture", ids=[point], with_payload=False, with_vectors=True)
    assert stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("point_override,vector", [
    (True, [0.1, 0.2]), (False, None), (False, [0.1]),
    (False, [float("nan"), 0.2]), (False, [True, 0.2]),
])
async def test_wrong_point_or_bad_vector_is_not_ready(point_override, vector):
    point = str(uuid.uuid4())
    stream = Stream([[(uuid.uuid4(), point)]])
    session = SimpleNamespace(stream=AsyncMock(return_value=stream))
    record = SimpleNamespace(id=str(uuid.uuid4()) if point_override else point, vector=vector)
    qdrant = SimpleNamespace(retrieve=AsyncMock(return_value=[record]))
    assert not await has_retrievable_vector(session, qdrant, "kb_fixture", 2, SimpleNamespace(id=uuid.uuid4()))
    assert stream.closed


@pytest.mark.asyncio
async def test_qdrant_failure_closes_stream_and_propagates():
    stream = Stream([[(uuid.uuid4(), str(uuid.uuid4()))]])
    session = SimpleNamespace(stream=AsyncMock(return_value=stream))
    qdrant = SimpleNamespace(retrieve=AsyncMock(side_effect=RuntimeError("fixture")))
    with pytest.raises(RuntimeError):
        await has_retrievable_vector(session, qdrant, "kb_fixture", 2, SimpleNamespace(id=uuid.uuid4()))
    assert stream.closed


@pytest.mark.asyncio
async def test_later_batch_can_satisfy_readiness():
    first = [(uuid.uuid4(), str(uuid.uuid4())) for _ in range(128)]
    doc, point = uuid.uuid4(), str(uuid.uuid4())
    stream = Stream([first, [(doc, point)]])
    session = SimpleNamespace(stream=AsyncMock(return_value=stream), scalar=AsyncMock(return_value=doc))
    qdrant = SimpleNamespace(retrieve=AsyncMock(side_effect=[[], [SimpleNamespace(id=point, vector=[0.1, 0.2])]]))
    with patch("app.services.rag.publication_readiness._lock_document_ai", new_callable=AsyncMock):
        assert await has_retrievable_vector(session, qdrant, "kb_fixture", 2, SimpleNamespace(id=uuid.uuid4()))
    assert qdrant.retrieve.await_count == 2
    assert len(qdrant.retrieve.await_args_list[0].kwargs["ids"]) == 128
    assert stream.closed


@pytest.mark.asyncio
async def test_recheck_failure_rejects_a_vector_that_was_valid_at_first():
    doc, point = uuid.uuid4(), str(uuid.uuid4())
    stream = Stream([[(doc, point)]])
    session = SimpleNamespace(stream=AsyncMock(return_value=stream), scalar=AsyncMock(return_value=None))
    qdrant = SimpleNamespace(retrieve=AsyncMock(return_value=[SimpleNamespace(id=point, vector=[0.1, 0.2])]))
    with patch("app.services.rag.publication_readiness._lock_document_ai", new_callable=AsyncMock) as lock:
        assert not await has_retrievable_vector(session, qdrant, "kb_fixture", 2, SimpleNamespace(id=uuid.uuid4()))
        lock.assert_awaited_once()
    assert stream.closed


@pytest.mark.asyncio
async def test_candidates_are_locked_in_document_order_even_if_qdrant_reverses_them():
    first_doc = uuid.UUID("00000000-0000-4000-8000-000000000001")
    second_doc = uuid.UUID("00000000-0000-4000-8000-000000000002")
    first_point, second_point = str(uuid.uuid4()), str(uuid.uuid4())
    stream = Stream([[(first_doc, first_point), (second_doc, second_point)]])
    session = SimpleNamespace(stream=AsyncMock(return_value=stream), scalar=AsyncMock(side_effect=[None, second_doc]))
    records = [SimpleNamespace(id=second_point, vector=[0.1, 0.2]), SimpleNamespace(id=first_point, vector=[0.1, 0.2])]
    qdrant = SimpleNamespace(retrieve=AsyncMock(return_value=records))
    with patch("app.services.rag.publication_readiness._lock_document_ai", new_callable=AsyncMock) as lock:
        assert await has_retrievable_vector(session, qdrant, "kb_fixture", 2, SimpleNamespace(id=uuid.uuid4()))
    assert [call.args[2] for call in lock.await_args_list] == [first_doc, second_doc]
    assert stream.closed
