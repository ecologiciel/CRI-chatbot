"""Block known WhatsApp sender methods in a standalone evaluation process.

This process-wide patch is not a network firewall and must never be installed
in an API or worker process. Direct HTTP and other senders are outside its scope.
"""

from contextlib import ExitStack, contextmanager
from unittest.mock import patch


@contextmanager
def block_whatsapp_sender():
    from app.services.whatsapp.sender import WhatsAppSenderService

    attempts = []

    async def blocked(*args, **kwargs):
        attempts.append(True)
        raise RuntimeError("WhatsApp sender blocked during evaluation")

    with ExitStack() as stack:
        for name in ("send_text", "send_buttons", "send_list", "send_template", "mark_as_read", "_send_request"):
            stack.enter_context(patch.object(WhatsAppSenderService, name, blocked))
        yield attempts


def guard_graph(graph, attempts):
    async def guarded(*args, **kwargs):
        result = await graph(*args, **kwargs)
        if attempts:
            raise RuntimeError("Blocked outbound attempt")
        return result

    return guarded
