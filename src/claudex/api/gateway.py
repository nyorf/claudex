import hmac
import json
import re
import secrets
import time
from collections.abc import Callable, Mapping
from contextlib import aclosing, suppress
from secrets import compare_digest
from typing import Annotated
from uuid import UUID

import anyio
import httpx2
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from claudex.api.errors import ErrorResponse, gateway_error
from claudex.api.wire import (
    MessagesRequest,
    ModelCapabilities,
    ModelEffortCapabilities,
    ModelEffortTier,
    ModelInfo,
    ModelList,
)
from claudex.domain.accounts import AccountError, TokenProvider
from claudex.domain.gateway import GatewayError, InvalidMessagesRequestError, UnknownModelError
from claudex.domain.models import ModelRoute, resolve_route
from claudex.domain.readiness import readiness_proof
from claudex.domain.translation import InferenceRequest, Payload, prepare_request
from claudex.infrastructure.response_trace import ResponseTrace
from claudex.infrastructure.responses import ResponsesClient
from claudex.observability.openai_trace import TraceSink, TraceValue
from claudex.services.inference import TranslatedInference

_MAX_BODY_BYTES = 32 * 1024 * 1024
_HEARTBEAT_SECONDS = 15
_READINESS_CHALLENGE = re.compile(r"[a-f0-9]{64}\Z")
_SESSION_ID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)


class _UnauthorizedError(Exception):
    pass


class _BodyTooLargeError(Exception):
    pass


class _Shutdown:
    def __init__(self, token: bytes, stop: Callable[[], None] | None) -> None:
        self._token = token
        self._stop = stop
        self._challenges: dict[str, float] = {}

    async def challenge(self) -> JSONResponse:
        now = time.monotonic()
        for nonce, expires in list(self._challenges.items()):
            if expires <= now:
                del self._challenges[nonce]
        if len(self._challenges) >= 128:
            return JSONResponse({"error": "Too many pending requests."}, status_code=429)
        nonce = secrets.token_hex(32)
        self._challenges[nonce] = now + 15
        return JSONResponse(
            {"challenge": nonce, "proof": readiness_proof(self._token, nonce)},
            headers={"Cache-Control": "no-store"},
        )

    async def shutdown(self, request: Request) -> Response:
        challenges = request.headers.getlist("x-claudex-challenge")
        proofs = request.headers.getlist("x-claudex-proof")
        if (
            self._stop is None
            or len(challenges) != 1
            or _READINESS_CHALLENGE.fullmatch(challenges[0]) is None
            or len(proofs) != 1
            or _READINESS_CHALLENGE.fullmatch(proofs[0]) is None
        ):
            raise _UnauthorizedError
        challenge = challenges[0]
        expiry = self._challenges.pop(challenge, 0)
        proof = hmac.digest(
            self._token, b"claudex-stop-v1:" + challenge.encode("ascii"), "sha256"
        ).hex()
        if expiry <= time.monotonic() or not compare_digest(proofs[0], proof):
            raise _UnauthorizedError
        self._stop()
        return Response(status_code=204, headers={"Cache-Control": "no-store"})


def create_gateway(
    routes: dict[str, ModelRoute],
    *,
    client: httpx2.AsyncClient,
    token_provider: TokenProvider,
    gateway_token: str,
    happier_token: str | None = None,
    stop: Callable[[], None] | None = None,
    aliases: dict[str, str] | None = None,
    families: dict[str, str] | None = None,
    openai_trace: TraceSink | None = None,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.openai_trace = openai_trace
    app.add_exception_handler(ValidationError, _validation_error)
    app.add_exception_handler(_BodyTooLargeError, _body_size_error)
    app.add_exception_handler(_UnauthorizedError, _auth_error)
    app.add_exception_handler(ClientDisconnect, _client_disconnect)
    router = APIRouter()
    upstream = ResponsesClient(client, token_provider)
    route_snapshot = dict(routes)
    alias_snapshot = dict(aliases or {})
    family_snapshot = dict(families or {})
    expected_token = gateway_token.encode("utf-8")
    happier = happier_token.encode("utf-8") if happier_token else None
    fingerprint_key = secrets.token_bytes(32) if openai_trace is not None else None
    shutdown = _Shutdown(expected_token, stop)
    router.add_api_route("/control/challenge", shutdown.challenge, methods=["GET"])
    router.add_api_route("/control/stop", shutdown.shutdown, methods=["POST"])

    async def authenticated(request: Request) -> None:
        scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
        supplied = bearer if scheme.lower() == "bearer" else request.headers.get("x-api-key", "")
        credential = supplied.encode("utf-8")
        if not supplied or not (
            compare_digest(credential, expected_token)
            or (happier is not None and compare_digest(credential, happier))
        ):
            raise _UnauthorizedError

    @router.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/health/ready")
    async def ready(request: Request) -> JSONResponse:
        challenges = request.headers.getlist("x-claudex-challenge")
        headers = {"Cache-Control": "no-store"}
        if len(challenges) != 1 or _READINESS_CHALLENGE.fullmatch(challenges[0]) is None:
            return JSONResponse(
                {"error": "Invalid readiness request."}, status_code=400, headers=headers
            )
        return JSONResponse(
            {"proof": readiness_proof(expected_token, challenges[0])}, headers=headers
        )

    @router.head("/api/hello", status_code=204)
    async def hello() -> Response:
        return Response(status_code=204)

    @router.get("/v1/models", dependencies=[Depends(authenticated)])
    async def models() -> ModelList:
        data = [
            ModelInfo(
                id=alias,
                display_name=route.label,
                max_input_tokens=route.context_window,
                capabilities=ModelCapabilities(
                    effort=ModelEffortCapabilities(
                        supported=bool(route.efforts),
                        low=ModelEffortTier(supported="low" in route.efforts),
                        medium=ModelEffortTier(supported="medium" in route.efforts),
                        high=ModelEffortTier(supported="high" in route.efforts),
                        xhigh=ModelEffortTier(supported="xhigh" in route.efforts),
                        max=ModelEffortTier(supported="max" in route.efforts),
                    )
                ),
            )
            for alias, route in route_snapshot.items()
        ]
        return ModelList(
            data=data,
            first_id=data[0].id if data else None,
            last_id=data[-1].id if data else None,
        )

    @router.post("/v1/messages", response_model=None, dependencies=[Depends(authenticated)])
    async def messages(
        request: Request,
        body: Annotated[MessagesRequest, Depends(_messages_body)],
    ) -> Response:
        translation_started = time.monotonic() if openai_trace is not None else None
        try:
            inference = prepare_request(
                body.model_dump(exclude_none=True), route_snapshot, alias_snapshot, family_snapshot
            )
        except InvalidMessagesRequestError as exc:
            error = gateway_error(exc)
            _trace_translation_rejection(request, exc, error.status, body)
            return _error_json(error)
        translation_ms = (
            int((time.monotonic() - translation_started) * 1000)
            if translation_started is not None
            else None
        )
        session_ids = request.headers.getlist("x-claude-code-session-id")
        session_id = None
        trace_session = None
        if len(session_ids) == 1 and _SESSION_ID.fullmatch(session_ids[0]):
            normalized = session_ids[0].lower().encode("ascii")
            raw = hmac.digest(expected_token, b"claudex-cache-session-v1:" + normalized, "sha256")
            session_id = str(UUID(bytes=raw[:16], version=4))
            if openai_trace:
                diagnostic = hmac.digest(
                    expected_token, b"claudex-trace-session-v1:" + normalized, "sha256"
                )
                trace_session = str(UUID(bytes=diagnostic[:16], version=4))
        trace = (
            ResponseTrace(
                openai_trace,
                requested_tokens=body.max_tokens,
                stream=body.stream,
                session=trace_session,
                client=_client_trace_fields(
                    request, body, session_ids, route_snapshot, alias_snapshot, family_snapshot
                )
                | {
                    "client_body_bytes": getattr(request.state, "received_body_bytes", None),
                    "client_body_read_ms": getattr(request.state, "body_read_ms", None),
                    "client_body_validation_ms": getattr(request.state, "body_validation_ms", None),
                    "client_translation_ms": translation_ms,
                },
                fingerprint_key=fingerprint_key,
            )
            if openai_trace
            else None
        )
        return _InferenceResponse(upstream, inference, session_id, trace)

    app.include_router(router)
    return app


async def _messages_body(request: Request) -> MessagesRequest:
    tracing = request.app.state.openai_trace is not None
    started = time.monotonic() if tracing else None
    length = request.headers.get("content-length")
    if length is not None and length.isascii() and length.isdecimal():
        digits = length.lstrip("0") or "0"
        if tracing:
            request.state.declared_body_bytes = int(digits) if len(digits) <= 8 else None
        if len(digits) > 8 or int(digits) > _MAX_BODY_BYTES:
            raise _BodyTooLargeError
    data = bytearray()
    async for chunk in request.stream():
        if tracing:
            request.state.received_body_bytes = len(data) + len(chunk)
        if len(data) + len(chunk) > _MAX_BODY_BYTES:
            raise _BodyTooLargeError
        data.extend(chunk)
    if started is None:
        return MessagesRequest.model_validate_json(data)
    read_finished = time.monotonic()
    request.state.received_body_bytes = len(data)
    request.state.body_read_ms = int((read_finished - started) * 1000)
    body = MessagesRequest.model_validate_json(data)
    request.state.body_validation_ms = int((time.monotonic() - read_finished) * 1000)
    return body


def _client_trace_fields(
    request: Request,
    body: MessagesRequest,
    session_ids: list[str],
    routes: Mapping[str, ModelRoute],
    aliases: Mapping[str, str],
    families: Mapping[str, str],
) -> dict[str, TraceValue]:
    if not session_ids:
        session_status = "missing"
    elif len(session_ids) != 1:
        session_status = "multiple"
    elif _SESSION_ID.fullmatch(session_ids[0]) is None:
        session_status = "invalid"
    else:
        session_status = "valid"
    tools = body.tools or []
    if tools:
        shape = "with_tools"
    elif not body.stream and body.max_tokens in (2112, 10240):
        shape = "possible_auto_check"
    else:
        shape = "tool_free"
    blocks = [
        block
        for message in body.messages
        if isinstance(message.content, list)
        for block in message.content
    ]
    route = resolve_route(body.model, routes, aliases, families)
    return {
        "client_route": route,
        "client_context_window": routes[route].context_window if route is not None else None,
        "client_request_shape": shape,
        "client_request_class_hint": _header_hint(
            request,
            "x-claude-code-request-class",
            frozenset({"main", "subagent", "workflow", "compaction", "auxiliary", "side_reply"}),
        ),
        "client_compaction_hint": _header_hint(
            request, "x-claude-code-compaction", frozenset({"auto", "manual", "reactive"})
        ),
        "client_context_compacted_hint": _header_hint(
            request, "x-claude-code-context-compacted", frozenset({"auto", "manual", "reactive"})
        ),
        "client_first_party_compaction_hint": _header_hint(
            request, "x-cc-compaction-request", frozenset({"auto", "manual", "reactive"})
        ),
        "client_first_party_context_compacted_hint": _header_hint(
            request, "x-cc-context-compacted", frozenset({"auto", "manual", "reactive"})
        ),
        "client_session_header_status": session_status,
        "client_messages": len(body.messages),
        "client_user_messages": sum(message.role == "user" for message in body.messages),
        "client_assistant_messages": sum(message.role == "assistant" for message in body.messages),
        "client_system_messages": sum(message.role == "system" for message in body.messages),
        "client_last_message_role": body.messages[-1].role,
        "client_system_present": body.system is not None,
        "client_tool_definitions": len(tools),
        "client_tool_uses": sum(block.get("type") == "tool_use" for block in blocks),
        "client_tool_results": sum(block.get("type") == "tool_result" for block in blocks),
        "client_images": sum(block.get("type") == "image" for block in blocks),
        "client_compaction_blocks": _compaction_blocks(body),
        "client_context_management_present": body.context_management is not None,
        "client_stop_sequences": len(body.stop_sequences or []),
        "client_structured_output": bool(body.output_format)
        or bool(body.output_config and body.output_config.format),
    }


def _header_hint(request: Request, name: str, values: frozenset[str]) -> str:
    headers = request.headers.getlist(name)
    if not headers:
        return "missing"
    if len(headers) != 1:
        return "multiple"
    return headers[0] if headers[0] in values else "unknown"


def _compaction_blocks(body: MessagesRequest) -> int:
    return sum(
        block.get("type") in ("compaction", "compact")
        for message in body.messages
        if isinstance(message.content, list)
        for block in message.content
    )


def _trace_rejection(request: Request, stage: str, status: int, **fields: TraceValue) -> None:
    if request.method != "POST" or request.url.path != "/v1/messages":
        return
    sink: TraceSink | None = request.app.state.openai_trace
    if sink is None:
        return
    with suppress(Exception):
        sink(
            "request_rejected",
            request_id=secrets.token_hex(16),
            stage=stage,
            http_status=status,
            declared_body_bytes=getattr(request.state, "declared_body_bytes", None),
            received_body_bytes=getattr(request.state, "received_body_bytes", None),
            **fields,
        )


def _trace_translation_rejection(
    request: Request, exc: InvalidMessagesRequestError, status: int, body: MessagesRequest
) -> None:
    if request.app.state.openai_trace is not None:
        _trace_rejection(
            request,
            "unknown_model" if isinstance(exc, UnknownModelError) else "translation",
            status,
            client_context_management_present=body.context_management is not None,
            client_compaction_blocks=_compaction_blocks(body),
        )


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    if request.app.state.openai_trace is not None:
        details = (
            exc.errors(include_input=False, include_context=False, include_url=False)
            if isinstance(exc, ValidationError)
            else []
        )
        stage = (
            "malformed_json"
            if any(error["type"] == "json_invalid" for error in details)
            else "validation"
        )
        _trace_rejection(request, stage, 400)
    return _error_json(
        ErrorResponse(400, "invalid_request_error", "Send a valid Claude Messages request body.")
    )


async def _body_size_error(request: Request, _exc: Exception) -> JSONResponse:
    _trace_rejection(request, "body_size", 413)
    return _error_json(ErrorResponse(413, "request_too_large", "The request exceeds 32 MiB."))


async def _auth_error(request: Request, _exc: Exception) -> JSONResponse:
    _trace_rejection(request, "authentication", 401)
    return _error_json(
        ErrorResponse(401, "authentication_error", "Supply this launch's Claudex gateway token.")
    )


async def _client_disconnect(request: Request, _exc: Exception) -> Response:
    _trace_rejection(request, "client_disconnect", 499)
    return Response(status_code=499)


def _error_json(error: ErrorResponse) -> JSONResponse:
    return JSONResponse(error.payload(), status_code=error.status, headers=error.headers())


def _sse(payload: Payload) -> bytes:
    return (
        f"event: {payload['type']}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()
    )


class _InferenceResponse(Response):
    def __init__(
        self,
        upstream: ResponsesClient,
        inference: InferenceRequest,
        session_id: str | None,
        trace: ResponseTrace | None,
    ) -> None:
        super().__init__()
        self._upstream = upstream
        self._inference = inference
        self._session_id = session_id
        self._trace = trace
        self._outcome = "cancelled"
        self._message_id: str | None = None
        self._disconnected = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            async with anyio.create_task_group() as tasks:

                async def cancel_on_disconnect() -> None:
                    while (await receive())["type"] != "http.disconnect":
                        pass
                    self._disconnected = True
                    tasks.cancel_scope.cancel()

                tasks.start_soon(cancel_on_disconnect)
                try:
                    await self._respond(scope, receive, send)
                finally:
                    tasks.cancel_scope.cancel()
        finally:
            if self._trace:
                outcome = self._outcome
                if self._disconnected and outcome == "cancelled":
                    outcome = "disconnected"
                self._trace.finish(outcome, message_id=self._message_id)

    async def _respond(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            async with self._upstream.events(
                self._inference.payload, session_id=self._session_id, trace=self._trace
            ) as events:
                translated = TranslatedInference(self._inference, events)
                if self._trace:
                    self._message_id = translated.message()["id"]
                if self._inference.stream:
                    self._outcome = await _write_stream(translated, send)
                else:
                    await JSONResponse(await translated.collect())(scope, receive, send)
                    self._outcome = "completed"
        except (GatewayError, InvalidMessagesRequestError, AccountError) as exc:
            await _error_json(gateway_error(exc))(scope, receive, send)
            self._outcome = "gateway_error"


async def _write_stream(translated: TranslatedInference, send: Send) -> str:
    headers = [(b"content-type", b"text/event-stream"), (b"cache-control", b"no-cache")]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    lock = anyio.Lock()
    terminal: Payload = {"type": "message_stop"}
    outcome = "completed"

    async def write(payload: Payload) -> None:
        async with lock:
            await send({"type": "http.response.body", "body": _sse(payload), "more_body": True})

    async def keepalive() -> None:
        while True:
            await anyio.sleep(_HEARTBEAT_SECONDS)
            await write({"type": "ping"})

    await write({"type": "message_start", "message": translated.message()})
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(keepalive)
        try:
            async with aclosing(translated.events()) as events:
                async for event in events:
                    if event["type"] == "message_stop":
                        break
                    await write(event)
        except GatewayError as exc:
            terminal = gateway_error(exc).payload()
            outcome = "stream_error"
        finally:
            tasks.cancel_scope.cancel()
    await send({"type": "http.response.body", "body": _sse(terminal), "more_body": False})
    return outcome
