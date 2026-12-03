"""Limit contact-import multipart bodies while the ASGI server receives them."""
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_CONTACT_IMPORT_BYTES = 10 * 1024 * 1024
# Multipart boundaries and headers need space in addition to the file itself.
MAX_CONTACT_IMPORT_BODY_BYTES = MAX_CONTACT_IMPORT_BYTES + 64 * 1024
CONTACT_IMPORT_PATH = "/api/v1/contacts/import"


class ContactUploadLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (scope["type"] != "http" or scope.get("method") != "POST"
                or scope.get("path") != CONTACT_IMPORT_PATH):
            await self.app(scope, receive, send)
            return

        for key, value in scope.get("headers", []):
            if (key.lower() == b"content-length" and value.isdigit()
                    and (len(value) > 19 or int(value) > MAX_CONTACT_IMPORT_BODY_BYTES)):
                response = JSONResponse({"detail": "Fichier trop volumineux (max 10 Mo)"}, status_code=413)
                await response(scope, receive, send)
                return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_CONTACT_IMPORT_BODY_BYTES:
                    # Raised inside FastAPI's exception middleware; Starlette's
                    # multipart parser closes temporary files on failure.
                    raise HTTPException(status_code=413, detail="Fichier trop volumineux (max 10 Mo)")
            return message

        await self.app(scope, limited_receive, send)
