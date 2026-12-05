"""Session-bound CSRF protection and no-store responses for the notes workspace."""

from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


class NotesSecurityMiddleware:
    # Install inside SessionMiddleware so a signed session is available.
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        session = scope.get("session", {})
        token = session.get("csrf_token")
        if not token:
            token = session["csrf_token"] = secrets.token_urlsafe(32)
        scope.setdefault("state", {})["csrf_token"] = token
        notes_path = request.url.path == "/notes" or request.url.path.startswith(
            "/notes/"
        )
        if notes_path and request.method not in {"GET", "HEAD", "OPTIONS"}:
            supplied = request.headers.get("x-csrf-token", "")
            origin = request.headers.get("origin")
            same_origin = True
            if origin:
                try:
                    parsed = urlsplit(origin)
                    same_origin = (parsed.scheme, parsed.netloc) == (
                        request.url.scheme,
                        request.url.netloc,
                    )
                except ValueError:
                    same_origin = False
            if (
                not supplied
                or not secrets.compare_digest(supplied.encode(), token.encode())
                or not same_origin
                or request.headers.get("sec-fetch-site") == "cross-site"
            ):
                response = JSONResponse(
                    {
                        "detail": "Security check failed. Reload the workspace before retrying; export any unsaved draft first."
                    },
                    status_code=403,
                )
                return await response(scope, receive, send)

        private = notes_path or request.url.path in {"/", "/dashboard", "/account"}

        async def private_send(message):
            if private and message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers = [
                    (key, value)
                    for key, value in headers
                    if key.lower() != b"cache-control"
                ]
                headers.extend(
                    [
                        (b"cache-control", b"private, no-store"),
                        (b"x-content-type-options", b"nosniff"),
                    ]
                )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, private_send)
