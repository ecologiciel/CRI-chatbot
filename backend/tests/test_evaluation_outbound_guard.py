"""Known sender entry points are blocked without network or real recipients."""

import asyncio

import pytest

from app.core.evaluation_outbound_guard import block_whatsapp_sender, guard_graph
from app.services.whatsapp.sender import WhatsAppSenderService


@pytest.mark.parametrize("method", ["send_text", "send_buttons", "send_list", "send_template",
                                    "mark_as_read", "_send_request"])
def test_known_sender_methods_blocked_and_restored(method):
    original = getattr(WhatsAppSenderService, method)
    with block_whatsapp_sender() as attempts:
        with pytest.raises(RuntimeError, match="blocked"):
            asyncio.run(getattr(WhatsAppSenderService(), method)())
        assert len(attempts) == 1
    assert getattr(WhatsAppSenderService, method) is original


def test_swallowed_sender_failure_still_aborts_graph():
    async def graph():
        try:
            await WhatsAppSenderService().send_text()
        except RuntimeError:
            pass
        return {"response": "ignored"}

    with block_whatsapp_sender() as attempts:
        with pytest.raises(RuntimeError, match="Blocked outbound"):
            asyncio.run(guard_graph(graph, attempts)())


def test_cancellation_is_preserved():
    async def graph():
        raise asyncio.CancelledError()

    with block_whatsapp_sender() as attempts:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(guard_graph(graph, attempts)())
