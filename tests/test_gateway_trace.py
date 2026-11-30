import json

import httpx2
import pytest

from claudex.api.gateway import create_gateway
from claudex.domain.models import ModelRoute
from claudex.observability.openai_trace import TraceValue


class Tokens:
    async def access_token(self, *, refresh_if: str | None = None) -> str:
        return "first-secret" if refresh_if is None else "second-secret"


@pytest.mark.parametrize("stream", [True, False])
async def test_trace_captures_attempts_and_raw_usage_without_content(stream: bool) -> None:
    records: list[tuple[str, dict[str, TraceValue]]] = []
    sent: list[bytes] = []

    def record(event: str, /, **fields: TraceValue) -> None:
        records.append((event, fields))

    def send(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.content)
        if len(sent) == 1:
            return httpx2.Response(401)
        response = {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [],
                "usage": {
                    "input_tokens": 61,
                    "input_tokens_details": {"cached_tokens": 11, "cache_write_tokens": 3},
                    "output_tokens": 7,
                    "output_tokens_details": {"reasoning_tokens": 4},
                    "total_tokens": 68,
                },
            },
        }
        return httpx2.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=f"data: {json.dumps(response)}\n\n",
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(send)) as upstream:
        app = create_gateway(
            {"opus": ModelRoute("gpt-test", "Test", 10000, {"high": "high"})},
            client=upstream,
            token_provider=Tokens(),
            gateway_token="gateway-secret",
            openai_trace=record,
        )
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://local"
        ) as client:
            result = await client.post(
                "/v1/messages",
                headers={
                    "Authorization": "Bearer gateway-secret",
                    "x-claude-code-request-class": "compaction",
                    "x-claude-code-compaction": "manual",
                    "x-claude-code-context-compacted": "private-header-value",
                    "x-cc-compaction-request": "private-header-value",
                },
                json={
                    "model": "opus",
                    "messages": [{"role": "user", "content": "private-é-prompt"}],
                    "max_tokens": 99,
                    "stream": stream,
                },
            )
    assert result.status_code == 200
    assert len(sent) == 2
    starts = [fields for event, fields in records if event == "upstream_attempt_started"]
    attempts = [fields for event, fields in records if event == "upstream_attempt_finished"]
    assert len(starts) == len(attempts) == 2
    assert starts[0]["body_bytes"] == len(sent[0])
    assert starts[0]["output_cap_present"] is False
    assert starts[0]["output_cap"] is None
    assert attempts[0]["http_status"] == 401
    assert attempts[0]["upstream_outcome"] == "http_rejected"
    assert attempts[0]["input_tokens"] is None
    assert attempts[1]["upstream_outcome"] == "completed"
    assert attempts[1]["cached_input_tokens"] == 11
    assert attempts[1]["reasoning_tokens"] == 4
    assert attempts[1]["total_tokens"] == 68
    assert [fields["outcome"] for event, fields in records if event == "credential_refresh"] == [
        "started",
        "completed",
    ]
    assert [fields["outcome"] for event, fields in records if event == "request_finished"] == [
        "completed"
    ]
    client = next(fields for event, fields in records if event == "request_started")
    assert client["client_route"] == "opus"
    assert client["client_context_window"] == 10_000
    assert client["client_request_shape"] == "tool_free"
    assert client["client_session_header_status"] == "missing"
    assert client["client_messages"] == 1
    assert client["client_user_messages"] == 1
    assert client["client_request_class_hint"] == "compaction"
    assert client["client_compaction_hint"] == "manual"
    assert client["client_context_compacted_hint"] == "unknown"
    assert client["client_first_party_compaction_hint"] == "unknown"
    assert isinstance(client["client_body_bytes"], int)
    serialized = json.dumps(records, ensure_ascii=False)
    for secret in (
        "private-é-prompt",
        "private-header-value",
        "first-secret",
        "second-secret",
        "gateway-secret",
    ):
        assert secret not in serialized


async def test_trace_reports_streamed_rejection_with_http_200() -> None:
    records: list[tuple[str, dict[str, TraceValue]]] = []

    def record(event: str, /, **fields: TraceValue) -> None:
        records.append((event, fields))

    def send(_request: httpx2.Request) -> httpx2.Response:
        response = {
            "type": "response.failed",
            "response": {
                "error": {
                    "code": "subscription_sharing_usage_limit_exceeded",
                    "message": "private-error-text",
                }
            },
        }
        return httpx2.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=f"data: {json.dumps(response)}\n\n",
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(send)) as upstream:
        app = create_gateway(
            {"opus": ModelRoute("gpt-test", "Test", 10000, {"high": "high"})},
            client=upstream,
            token_provider=Tokens(),
            gateway_token="gateway-secret",
            openai_trace=record,
        )
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://local"
        ) as client:
            result = await client.post(
                "/v1/messages",
                headers={"Authorization": "Bearer gateway-secret"},
                json={
                    "model": "opus",
                    "messages": [{"role": "user", "content": "hello"}],
                    "max_tokens": 99,
                    "stream": True,
                },
            )
    assert result.status_code == 200
    attempt = next(fields for event, fields in records if event == "upstream_attempt_finished")
    assert attempt["http_status"] == 200
    assert attempt["upstream_outcome"] == "sse_error"
    assert attempt["error_code"] == "subscription_sharing_usage_limit_exceeded"
    assert attempt["input_tokens"] is None
    assert "private-error-text" not in json.dumps(records)
    assert next(fields for event, fields in records if event == "request_finished")["outcome"] == (
        "stream_error"
    )


@pytest.mark.parametrize(
    ("body", "outcome"),
    [
        ('data: {"type":"response.in_progress"}\n\n', "ended_without_terminal"),
        ("data: invalid\n\n", "protocol_error"),
    ],
)
async def test_trace_classifies_broken_streams(body: str, outcome: str) -> None:
    records: dict[str, dict[str, TraceValue]] = {}

    def record(event: str, /, **fields: TraceValue) -> None:
        records[event] = fields

    def send(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, text=body)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(send)) as upstream:
        app = create_gateway(
            {"opus": ModelRoute("gpt-test", "Test", 10000, {"high": "high"})},
            client=upstream,
            token_provider=Tokens(),
            gateway_token="gateway-secret",
            openai_trace=record,
        )
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://local"
        ) as client:
            response = await client.post(
                "/v1/messages",
                headers={"Authorization": "Bearer gateway-secret"},
                json={
                    "model": "opus",
                    "messages": [{"role": "user", "content": "hello"}],
                    "max_tokens": 99,
                    "stream": True,
                },
            )
    assert response.status_code == 200
    assert records["upstream_attempt_finished"]["upstream_outcome"] == outcome
    assert records["upstream_attempt_finished"]["input_tokens"] is None
    assert records["request_finished"]["outcome"] == "stream_error"


async def test_ingress_rejections_are_traced_without_request_content() -> None:
    records: list[tuple[str, dict[str, TraceValue]]] = []

    def record(event: str, /, **fields: TraceValue) -> None:
        records.append((event, fields))

    def send(_request: httpx2.Request) -> httpx2.Response:
        pytest.fail("A rejected request reached the upstream.")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(send)) as upstream:
        app = create_gateway(
            {"opus": ModelRoute("gpt-test", "Test", 10000, {"high": "high"})},
            client=upstream,
            token_provider=Tokens(),
            gateway_token="gateway-secret",
            openai_trace=record,
        )
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://local"
        ) as client:
            auth = {"Authorization": "Bearer gateway-secret"}
            body = {
                "model": "opus",
                "messages": [{"role": "user", "content": "private-prompt"}],
                "max_tokens": 99,
            }
            denied = await client.post("/v1/messages", json=body)
            malformed = await client.post(
                "/v1/messages", headers=auth, content=b'{"private-prompt":'
            )
            invalid = await client.post("/v1/messages", headers=auth, json={"private-prompt": 1})
            unknown = await client.post(
                "/v1/messages", headers=auth, json={**body, "model": "private-model"}
            )
            unsupported = await client.post(
                "/v1/messages", headers=auth, json={**body, "context_management": {}}
            )
            compaction = await client.post(
                "/v1/messages",
                headers=auth,
                json={
                    **body,
                    "messages": [
                        {
                            "role": "user",
                            "content": [{"type": "compaction", "content": "private-prompt"}],
                        }
                    ],
                },
            )
            too_large = await client.post(
                "/v1/messages", headers={**auth, "content-length": "33554433"}, content=b""
            )
    assert [
        r.status_code
        for r in (denied, malformed, invalid, unknown, unsupported, compaction, too_large)
    ] == [
        401,
        400,
        400,
        404,
        400,
        400,
        413,
    ]
    rejected = [fields for event, fields in records if event == "request_rejected"]
    assert [r["stage"] for r in rejected] == [
        "authentication",
        "malformed_json",
        "validation",
        "unknown_model",
        "translation",
        "translation",
        "body_size",
    ]
    assert rejected[-3]["client_context_management_present"] is True
    assert rejected[-2]["client_compaction_blocks"] == 1
    assert rejected[-1]["declared_body_bytes"] == 33_554_433
    assert all(r["http_status"] in (400, 401, 404, 413) for r in rejected)
    serialized = json.dumps(records)
    for private in ("private-prompt", "private-model", "gateway-secret"):
        assert private not in serialized


async def test_ingress_records_auto_shape_and_session_hint_without_prompt_data() -> None:
    records: list[tuple[str, dict[str, TraceValue]]] = []

    def record(event: str, /, **fields: TraceValue) -> None:
        records.append((event, fields))

    def send(_request: httpx2.Request) -> httpx2.Response:
        response = {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        }
        return httpx2.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=f"data: {json.dumps(response)}\n\n",
        )

    session = "f3e4a5b6-0111-4222-8333-444455556666"
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(send)) as upstream:
        app = create_gateway(
            {"opus": ModelRoute("gpt-test", "Test", 10000, {"high": "high"})},
            client=upstream,
            token_provider=Tokens(),
            gateway_token="gateway-secret",
            openai_trace=record,
        )
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://local"
        ) as client:
            response = await client.post(
                "/v1/messages",
                headers={
                    "Authorization": "Bearer gateway-secret",
                    "x-claude-code-session-id": session,
                    "x-claude-code-request-class": "private-source",
                    "x-claude-code-context-compacted": "auto",
                },
                json={
                    "model": "opus",
                    "messages": [{"role": "user", "content": "private-prompt"}],
                    "max_tokens": 2112,
                },
            )
    assert response.status_code == 200
    fields = next(data for event, data in records if event == "request_started")
    assert fields["client_request_shape"] == "possible_auto_check"
    assert fields["client_session_header_status"] == "valid"
    assert fields["client_request_class_hint"] == "unknown"
    assert fields["client_context_compacted_hint"] == "auto"
    assert fields["client_compaction_blocks"] == 0
    assert fields["client_context_management_present"] is False
    serialized = json.dumps(records)
    for private in (session, "private-source", "private-prompt", "gateway-secret"):
        assert private not in serialized
