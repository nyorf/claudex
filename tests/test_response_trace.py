import json
import os
from pathlib import Path

import httpx2

from claudex.api.gateway import create_gateway
from claudex.domain.models import ModelRoute
from claudex.infrastructure.windows_security import make_private
from claudex.observability.openai_trace import TraceValue, open_trace


class _Token:
    async def access_token(self, *, refresh_if: str | None = None) -> str:
        return "synthetic-token"


async def test_gateway_traces_wire_prefix_changes_and_reported_cache_diagnostics() -> None:
    records: list[tuple[str, dict[str, TraceValue]]] = []

    def trace(event: str, /, **fields: TraceValue) -> None:
        records.append((event, fields))

    def respond(_request: httpx2.Request) -> httpx2.Response:
        response = {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [{"type": "message", "content": []}],
                "usage": {
                    "input_tokens": 500,
                    "input_tokens_details": {"cached_tokens": 250},
                    "output_tokens": 3,
                    "total_tokens": 503,
                },
                "prompt_cache_diagnostics": {
                    "type": "cache_miss",
                    "reason": "input_changed",
                    "comparison_reusable_tokens": 400,
                    "cache_missed_tokens": 150,
                },
            },
        }
        return httpx2.Response(
            200,
            headers={
                "Content-Type": "text/event-stream",
                "x-request-id": "private-upstream-id",
                "openai-processing-ms": "49",
                "x-ratelimit-remaining-tokens": "42",
            },
            text=f"data: {json.dumps(response)}\n\n",
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as upstream:
        app = create_gateway(
            {"opus": ModelRoute("gpt-test", "Test", 300_000, {"high": "high"})},
            client=upstream,
            token_provider=_Token(),
            gateway_token="gateway-secret",
            openai_trace=trace,
        )
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://local"
        ) as client:
            for first_text, suffix in (("x" * 70_000, "a"), ("x" * 70_000, "b")):
                body = {
                    "model": "opus",
                    "system": "private instructions",
                    "messages": [{"role": "user", "content": first_text + suffix}],
                    "max_tokens": 99,
                }
                response = await client.post(
                    "/v1/messages", headers={"x-api-key": "gateway-secret"}, json=body
                )
                assert response.status_code == 200

    starts = [fields for event, fields in records if event == "upstream_attempt_started"]
    ends = [fields for event, fields in records if event == "upstream_attempt_finished"]
    assert len(starts) == len(ends) == 2
    assert starts[0]["wire_prefix_65536_hmac"] == starts[1]["wire_prefix_65536_hmac"]
    assert starts[0]["wire_prefix_hmac"] != starts[1]["wire_prefix_hmac"]
    assert starts[0]["wire_prefix_bytes"] == starts[0]["body_bytes"]
    assert starts[0]["wire_prefix_262144_hmac"] is None
    assert starts[0]["developer_hmac"] == starts[1]["developer_hmac"]
    assert starts[0]["tools_hmac"] == starts[1]["tools_hmac"]
    assert type(starts[0]["trace_prepare_ms"]) is int
    assert ends[0]["uncached_input_tokens"] == 250
    assert ends[0]["cache_diagnostic_type"] == "cache_miss"
    assert ends[0]["cache_diagnostic_reason"] == "input_changed"
    assert ends[0]["cache_comparison_reusable_tokens"] == 400
    assert ends[0]["cache_missed_tokens"] == 150
    assert ends[0]["output_messages"] == 1
    assert ends[0]["output_items"] == 1
    assert ends[0]["headers_ms"] is not None
    assert ends[0]["first_output_ms"] is not None
    assert ends[0]["upstream_request_id_present"] is True
    assert ends[0]["processing_ms"] == 49
    assert ends[0]["rate_remaining_tokens"] == 42
    serialized = json.dumps(records)
    for private_value in (
        "private instructions",
        "private-upstream-id",
        "gateway-secret",
        "synthetic-token",
        "x" * 100,
    ):
        assert private_value not in serialized


async def test_gateway_traces_tool_result_sizes_once_per_request(tmp_path: Path) -> None:
    sent: list[dict[str, object]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return httpx2.Response(401, json={"error": {"message": "private error"}})
        event = {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [],
                "usage": {"input_tokens": 30, "output_tokens": 1},
            },
        }
        return httpx2.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=f"data: {json.dumps(event)}\n\n",
        )

    tool_name = "Read" + "x" * 124
    calls = [
        {
            "type": "tool_use",
            "id": f"private_call_{index}",
            "name": tool_name,
            "input": {"path": "private-path"},
        }
        for index in range(34)
    ]
    results: list[dict[str, object]] = [
        {
            "type": "tool_result",
            "tool_use_id": f"private_call_{index}",
            "content": "private-é-result",
        }
        for index in range(34)
    ]
    results[0]["content"] = [
        {"type": "text", "text": "private-é-result"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "c2VjcmV0"},
        },
    ]
    results[0]["is_error"] = True
    body = {
        "model": "opus",
        "messages": [
            {"role": "user", "content": "private-prompt"},
            {"role": "assistant", "content": calls},
            {"role": "user", "content": results},
        ],
        "tools": [{"name": tool_name, "input_schema": {"type": "object"}}],
        "max_tokens": 99,
    }
    headers = {
        "x-api-key": "gateway-secret",
        "x-claude-code-session-id": "f3e4a5b6-0111-4222-8333-444455556666",
    }
    directory = tmp_path / "trace"
    with open_trace(directory, make_private=make_private if os.name == "nt" else None) as trace:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as upstream:
            app = create_gateway(
                {"opus": ModelRoute("gpt-test", "Test", 300_000, {"high": "high"})},
                client=upstream,
                token_provider=_Token(),
                gateway_token="gateway-secret",
                openai_trace=trace,
            )
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://local"
            ) as client:
                for _ in range(2):
                    response = await client.post("/v1/messages", headers=headers, json=body)
                    assert response.status_code == 200
                results[1]["content"] = "changed-result"
                response = await client.post("/v1/messages", headers=headers, json=body)
                assert response.status_code == 200
                headers["x-claude-code-session-id"] = "d3e4a5b6-0111-4222-8333-444455556666"
                response = await client.post("/v1/messages", headers=headers, json=body)
                assert response.status_code == 200

    records = [json.loads(line) for line in (directory / "openai.jsonl").read_text().splitlines()]
    batches = [record for record in records if record["event"] == "tool_result_sizes"]
    assert len(sent) == 5
    assert len(batches) == 8
    assert all(record["token_estimator"] == "utf8_bytes_div_4" for record in batches)
    assert [len(record["results"]) for record in batches] == [32, 2] * 4
    assert all(
        len(line) < 16 * 1024 for line in (directory / "openai.jsonl").read_bytes().splitlines()
    )
    first, second, changed, other_session = (batches[index]["results"] for index in (0, 2, 4, 6))
    assert first[0]["tool_name"] == tool_name
    assert first[0]["image_count"] == 1
    expected_text = "Tool execution failed." + "private-é-result"
    assert first[0]["text_utf8_bytes"] == len(expected_text.encode())
    assert first[0]["estimated_text_tokens"] == (len(expected_text.encode()) + 3) // 4
    translated = sent[0]["input"]
    assert isinstance(translated, list)
    output = translated[first[0]["input_item_index"]]["output"]
    assert first[0]["output_json_bytes"] == len(
        json.dumps(output, ensure_ascii=False, separators=(",", ":")).encode()
    )
    assert first[0]["result_hmac"] == second[0]["result_hmac"] == changed[0]["result_hmac"]
    assert first[1]["result_hmac"] != changed[1]["result_hmac"]
    assert changed[0]["result_hmac"] != other_session[0]["result_hmac"]
    serialized = json.dumps(records, ensure_ascii=False)
    for private in (
        "private-prompt",
        "private-path",
        "private_call_",
        "private-é-result",
        "c2VjcmV0",
    ):
        assert private not in serialized
