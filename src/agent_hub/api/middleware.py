"""Small ASGI middleware for request handling and public asset delivery."""

import logging
import re
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agent_hub.api.errors import error_payload

_AUTH_BODY_LIMIT = 16 * 1024
_CONFIG_BODY_LIMIT = 1024 * 1024
_HANDOVER_PLAN_BODY_LIMIT = 1024 * 1024
_HANDOVER_CANCEL_BODY_LIMIT = 4096
_HANDOVER_JSON_PATH = re.compile(
    r"/api/v1/runs/[^/]+/plugin-handovers(?:/[^/]+/cancel)?\Z"
)
_LOGGER = logging.getLogger(__name__)


def _accepts_gzip(header: str) -> bool:
    quality: dict[str, float] = {}
    for entry in header.lower().split(","):
        coding, _, parameter = entry.partition(";")
        key, _, weight = parameter.strip().partition("=")
        try:
            quality[coding.strip()] = float(weight) if key.rstrip() == "q" else 1
        except ValueError:
            quality[coding.strip()] = 0
    return 0 < quality.get("gzip", quality.get("*", 0)) <= 1


class WebAssetCompressionMiddleware:
    """Compress public JavaScript and CSS while preserving identity byte ranges."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.gzip = GZipMiddleware(app, compresslevel=6)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "GET":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if not path.startswith("/assets/") or not path.endswith((".js", ".css")):
            await self.app(scope, receive, send)
            return
        headers = MutableHeaders(raw=list(scope["headers"]))
        if "range" in headers:
            await self.app(scope, receive, send)
            return

        # Starlette checks for a substring, so pass the negotiated encoding.
        accept_encoding = ", ".join(headers.getlist("accept-encoding"))
        headers["accept-encoding"] = "gzip" if _accepts_gzip(accept_encoding) else "identity"

        async def send_asset(message: Message) -> None:
            if message["type"] == "http.response.start":
                response = MutableHeaders(scope=message)
                if response.get("content-encoding") == "gzip":
                    response["accept-ranges"] = "none"
                    etag = response.get("etag")
                    if etag and not etag.startswith("W/"):
                        response["etag"] = f"W/{etag}"
            await send(message)

        await self.gzip({**scope, "headers": headers.raw}, receive, send_asset)


class StreamAbortedError(RuntimeError):
    """Safe signal to the server that a partially-started response must be aborted."""


class SafeExceptionMiddleware:
    """Turn unexpected request failures into a safe response inside Starlette's boundary."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False
        response_completed = False
        abort_started_stream = False

        async def tracked_send(message: Message) -> None:
            nonlocal response_started, response_completed
            if message["type"] == "http.response.start":
                response_started = True
            elif message["type"] == "http.response.body" and not message.get(
                "more_body", False
            ):
                response_completed = True
            await send(message)

        try:
            await self.app(scope, receive, tracked_send)
        except Exception as error:  # noqa: BLE001 - final HTTP safety boundary
            error_id = str(uuid4())
            _LOGGER.error(
                "unhandled_request_error error_id=%s error_type=%s response_started=%s",
                error_id,
                type(error).__name__,
                response_started,
            )
            if response_started:
                if not response_completed:
                    abort_started_stream = True
            else:
                response = JSONResponse(
                    status_code=500,
                    content=error_payload("internal_error", "internal server error"),
                    headers={"X-Error-ID": error_id},
                )
                await response(scope, receive, send)
        if abort_started_stream:
            _abort_started_stream()


def _abort_started_stream() -> None:
    raise StreamAbortedError("response stream aborted") from None


class RequestBodyLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = _body_limit(scope)
        if limit is None:
            await self.app(scope, receive, send)
            return
        content_length = _content_length(scope)
        if content_length is not None and content_length > limit:
            await _too_large(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                await self.app(scope, _single_message_receive(message), send)
                return
            chunk = message.get("body", b"")
            if len(chunk) > limit - len(body):
                await _too_large(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        buffered: Message = {
            "type": "http.request",
            "body": bytes(body),
            "more_body": False,
        }
        await self.app(scope, _single_message_receive(buffered), send)


def _body_limit(scope: Scope) -> int | None:
    if scope["type"] != "http" or scope.get("method") not in {"POST", "PUT", "PATCH"}:
        return None
    path = str(scope.get("path", ""))
    if path in {"/api/v1/setup", "/api/v1/auth/login"}:
        return _AUTH_BODY_LIMIT
    if path.startswith("/api/v1/config/"):
        return _CONFIG_BODY_LIMIT
    if scope.get("method") == "POST" and _HANDOVER_JSON_PATH.fullmatch(path):
        return (
            _HANDOVER_CANCEL_BODY_LIMIT
            if path.endswith("/cancel")
            else _HANDOVER_PLAN_BODY_LIMIT
        )
    return None


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name.lower() != b"content-length":
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    return None


def _single_message_receive(message: Message) -> Receive:
    delivered = False

    async def receive() -> Message:
        nonlocal delivered
        if not delivered:
            delivered = True
            return message
        return {"type": "http.disconnect"}

    return receive


async def _too_large(scope: Scope, receive: Receive, send: Send) -> None:
    response = JSONResponse(
        status_code=413,
        content=error_payload("request_too_large", "request body is too large"),
    )
    await response(scope, receive, send)
