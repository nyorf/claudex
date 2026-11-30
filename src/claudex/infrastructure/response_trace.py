import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import Mapping
from contextlib import suppress
from itertools import batched
from typing import Any

from claudex.infrastructure.tool_result_trace import tool_result_sizes
from claudex.observability.openai_trace import TraceSink, TraceValue

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
_ERRORS = frozenset(
    {
        "context_length_exceeded",
        "rate_limit_exceeded",
        "subscription_sharing_unsupported_capability",
        "subscription_sharing_usage_limit_exceeded",
        "subscription_sharing_usage_unavailable",
        "subscription_sharing_invalid_user",
        "subscription_sharing_route_not_supported",
        "subscription_sharing_user_not_eligible",
    }
)
_CACHE_DIAGNOSTIC_TYPES = frozenset(
    {"cache_hit", "cache_miss", "comparison_response_not_found", "unavailable"}
)
_CACHE_DIAGNOSTIC_REASONS = frozenset(
    {
        "model_changed",
        "prompt_cache_key_changed",
        "service_tier_changed",
        "tools_changed",
        "text_format_changed",
        "reasoning_effort_changed",
        "verbosity_changed",
        "context_compacted",
        "input_changed",
    }
)
_INCOMPLETE_REASONS = frozenset({"max_output_tokens", "content_filter"})
_SERVICE_TIERS = frozenset({"auto", "default", "flex", "priority", "scale", "standard"})
_HEADER_FIELDS = {
    "openai-processing-ms": "processing_ms",
    "retry-after": "retry_after_seconds",
    "x-ratelimit-limit-requests": "rate_limit_requests",
    "x-ratelimit-remaining-requests": "rate_remaining_requests",
    "x-ratelimit-limit-tokens": "rate_limit_tokens",
    "x-ratelimit-remaining-tokens": "rate_remaining_tokens",
}
_WIRE_PREFIX_CHECKPOINTS = (
    16_384,
    65_536,
    131_072,
    262_144,
    524_288,
    1_048_576,
    2_097_152,
    4_194_304,
)
_ESTIMATOR = "utf8_bytes_div_4"


def _number(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _error(value: Any) -> str | None:
    code = _object(value).get("code")
    if code is None:
        return None
    return code if isinstance(code, str) and code in _ERRORS else "other"


class ResponseTrace:
    def __init__(
        self,
        sink: TraceSink,
        *,
        requested_tokens: int,
        stream: bool,
        session: str | None,
        client: Mapping[str, TraceValue] | None = None,
        fingerprint_key: bytes | None = None,
    ) -> None:
        self._sink = sink
        self._fingerprint_key = fingerprint_key
        self.id = secrets.token_hex(16)
        self._session = session
        self._started = time.monotonic()
        self._attempt = 0
        self._attempt_started = 0.0
        self._first_event: int | None = None
        self._http_status: int | None = None
        self._upstream_outcome = "unobserved"
        self._error_code: str | None = None
        self._usage: dict[str, int | None] = {}
        self._finished = False
        self._attempt_active = False
        self._emit(
            "request_started",
            **{
                key: value
                for key, value in (client or {}).items()
                if key
                not in {
                    "event",
                    "request_id",
                    "requested_output_tokens",
                    "client_stream",
                    "session_correlation",
                }
            },
            requested_output_tokens=requested_tokens,
            client_stream=stream,
            session_correlation=session,
        )

    def _emit(self, event: str, **fields: TraceValue) -> None:
        with suppress(Exception):
            self._sink(event, request_id=self.id, **fields)

    def attempt_started(self, payload: dict[str, Any], body: bytes, session: bool) -> None:
        self._attempt += 1
        self._attempt_active = True
        self._attempt_started = time.monotonic()
        self._first_event = None
        self._first_output: int | None = None
        self._headers: int | None = None
        self._http_status = None
        self._upstream_outcome = "unobserved"
        self._error_code = None
        self._event_count = 0
        self._output_item_events = 0
        self._text_delta_events = 0
        self._tool_delta_events = 0
        self._output_messages: int | None = None
        self._output_tool_calls: int | None = None
        self._output_reasoning: int | None = None
        self._incomplete_reason: str | None = None
        self._cache_diagnostic_type: str | None = None
        self._cache_diagnostic_reason: str | None = None
        self._cache_comparison_reusable_tokens: int | None = None
        self._cache_missed_tokens: int | None = None
        self._service_tier: str | None = None
        self._headers_info: dict[str, TraceValue] = {}
        self._output_items: int | None = None
        self._usage = {
            "input_tokens": None,
            "cached_input_tokens": None,
            "cache_write_input_tokens": None,
            "output_tokens": None,
            "reasoning_tokens": None,
            "total_tokens": None,
        }
        model = payload.get("model")
        model = model if isinstance(model, str) and _MODEL.fullmatch(model) else "other"
        effort = _object(payload.get("reasoning")).get("effort")
        effort = effort if isinstance(effort, str) and effort in _EFFORTS else None
        items = payload.get("input")
        items = items if isinstance(items, list) else []
        namespaces = payload.get("tools")
        namespaces = namespaces if isinstance(namespaces, list) else []
        tool_count = sum(
            len(value["tools"])
            for value in namespaces
            if isinstance(value, dict) and isinstance(value.get("tools"), list)
        )
        choice = payload.get("tool_choice")
        if isinstance(choice, dict):
            choice = choice.get("type")
        choice = (
            choice
            if choice is None
            or (isinstance(choice, str) and choice in {"auto", "none", "required", "function"})
            else "other"
        )
        fingerprints: dict[str, TraceValue] = {"fingerprint_status": "disabled"}
        if self._fingerprint_key:
            fingerprints["fingerprint_status"] = "unavailable"
            with suppress(Exception):
                fingerprints = {
                    **self._request_fingerprints(body, items, namespaces),
                    "fingerprint_status": "recorded",
                }
        self._emit(
            "upstream_attempt_started",
            attempt=self._attempt,
            model=model,
            effort=effort,
            body_bytes=len(body),
            input_items=len(items),
            tool_definitions=tool_count,
            function_calls=sum(
                isinstance(item, dict) and item.get("type") == "function_call" for item in items
            ),
            function_results=sum(
                isinstance(item, dict) and item.get("type") == "function_call_output"
                for item in items
            ),
            upstream_stream=payload.get("stream") is True,
            upstream_store=payload.get("store") is True,
            output_cap_present="max_output_tokens" in payload,
            output_cap=_number(payload.get("max_output_tokens")),
            tool_choice=choice,
            session_header_present=session,
            input_developer_items=sum(
                isinstance(item, dict) and item.get("role") == "developer" for item in items
            ),
            input_user_items=sum(
                isinstance(item, dict) and item.get("role") == "user" for item in items
            ),
            input_assistant_items=sum(
                isinstance(item, dict) and item.get("role") == "assistant" for item in items
            ),
            trace_prepare_ms=int((time.monotonic() - self._attempt_started) * 1000),
            **fingerprints,
        )
        if self._attempt == 1:
            with suppress(Exception):
                sizing_started = time.monotonic()
                result_count = 0
                sizes = tool_result_sizes(items, self._fingerprint_key, self._session or self.id)
                for batch in batched(sizes, 32, strict=False):
                    result_count += len(batch)
                    self._emit(
                        "tool_result_sizes",
                        token_estimator=_ESTIMATOR,
                        results=list(batch),
                    )
                if result_count:
                    self._emit(
                        "tool_result_sizes_finished",
                        result_count=result_count,
                        sizing_ms=int((time.monotonic() - sizing_started) * 1000),
                    )
        self._attempt_started = time.monotonic()

    def _request_fingerprints(
        self, body: bytes, items: list[Any], namespaces: list[Any]
    ) -> dict[str, TraceValue]:
        assert self._fingerprint_key is not None
        results: dict[str, TraceValue] = {
            "wire_prefix_bytes": min(len(body), _WIRE_PREFIX_CHECKPOINTS[-1])
        }
        digest = hmac.new(self._fingerprint_key, b"claudex-wire-prefix-v1:", hashlib.sha256)
        view = memoryview(body)
        previous = 0
        for offset in _WIRE_PREFIX_CHECKPOINTS:
            if len(body) < offset:
                results[f"wire_prefix_{offset}_hmac"] = None
                continue
            digest.update(view[previous:offset])
            results[f"wire_prefix_{offset}_hmac"] = digest.hexdigest()
            previous = offset
        end = min(len(body), _WIRE_PREFIX_CHECKPOINTS[-1])
        digest.update(view[previous:end])
        results["wire_prefix_hmac"] = digest.hexdigest()
        developer = next(
            (item for item in items if isinstance(item, dict) and item.get("role") == "developer"),
            None,
        )
        for name, value in (("developer", developer), ("tools", namespaces)):
            fingerprint = hmac.new(
                self._fingerprint_key, f"claudex-{name}-v1:".encode(), hashlib.sha256
            )
            size = 0
            encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
            for chunk in encoder.iterencode(value):
                encoded = chunk.encode("utf-8")
                size += len(encoded)
                fingerprint.update(encoded)
            results[f"{name}_bytes"] = size
            results[f"{name}_hmac"] = fingerprint.hexdigest()
        return results

    def headers(self, status: int, headers: Mapping[str, str] | None = None) -> None:
        self._http_status = status
        self._headers = int((time.monotonic() - self._attempt_started) * 1000)
        if headers is not None:
            self._headers_info["upstream_request_id_present"] = bool(headers.get("x-request-id"))
            for name, field in _HEADER_FIELDS.items():
                raw = headers.get(name)
                self._headers_info[field] = (
                    _number(int(raw))
                    if raw is not None and len(raw) <= 19 and raw.isascii() and raw.isdecimal()
                    else None
                )
        if status >= 400:
            self._upstream_outcome = "http_rejected"

    def outcome(self, value: str, error_code: str | None = None) -> None:
        if self._upstream_outcome == "unobserved" or (
            self._upstream_outcome == "http_rejected" and value == "http_rejected"
        ):
            self._upstream_outcome = value
        if error_code is not None:
            self._error_code = error_code if error_code in _ERRORS else "other"

    def event(self, event: dict[str, Any]) -> None:
        self._event_count += 1
        if self._first_event is None:
            self._first_event = int((time.monotonic() - self._attempt_started) * 1000)
        kind = event.get("type")
        if self._first_output is None and (
            kind in {"response.output_text.delta", "response.function_call_arguments.delta"}
            or kind == "response.output_item.done"
            or (
                kind in {"response.completed", "response.incomplete"}
                and _object(event.get("response")).get("output")
            )
        ):
            self._first_output = int((time.monotonic() - self._attempt_started) * 1000)
        self._output_item_events += kind == "response.output_item.done"
        self._text_delta_events += kind == "response.output_text.delta"
        self._tool_delta_events += kind == "response.function_call_arguments.delta"
        if kind not in {"response.completed", "response.incomplete", "response.failed", "error"}:
            return
        response = _object(event.get("response"))
        output = response.get("output")
        if isinstance(output, list):
            self._output_items = len(output)
            self._output_messages = sum(
                isinstance(item, dict) and item.get("type") == "message" for item in output
            )
            self._output_tool_calls = sum(
                isinstance(item, dict) and item.get("type") == "function_call" for item in output
            )
            self._output_reasoning = sum(
                isinstance(item, dict) and item.get("type") == "reasoning" for item in output
            )
        reason = _object(response.get("incomplete_details")).get("reason")
        if reason is not None:
            self._incomplete_reason = (
                reason if isinstance(reason, str) and reason in _INCOMPLETE_REASONS else "other"
            )
        diagnostics = _object(response.get("prompt_cache_diagnostics"))
        diagnostic_type = diagnostics.get("type")
        if diagnostic_type is not None:
            self._cache_diagnostic_type = (
                diagnostic_type
                if isinstance(diagnostic_type, str) and diagnostic_type in _CACHE_DIAGNOSTIC_TYPES
                else "other"
            )
        diagnostic_reason = diagnostics.get("reason")
        if diagnostic_reason is not None:
            self._cache_diagnostic_reason = (
                diagnostic_reason
                if isinstance(diagnostic_reason, str)
                and diagnostic_reason in _CACHE_DIAGNOSTIC_REASONS
                else "other"
            )
        self._cache_comparison_reusable_tokens = _number(
            diagnostics.get("comparison_reusable_tokens")
        )
        self._cache_missed_tokens = _number(diagnostics.get("cache_missed_tokens"))
        tier = response.get("service_tier")
        if tier is not None:
            self._service_tier = (
                tier if isinstance(tier, str) and tier in _SERVICE_TIERS else "other"
            )
        if kind in {"response.failed", "error"}:
            self._upstream_outcome = "sse_error"
            failure = (
                response.get("error") if kind == "response.failed" else event.get("error", event)
            )
            self._error_code = _error(failure)
        else:
            self._upstream_outcome = "completed" if kind == "response.completed" else "incomplete"
        usage = _object(response.get("usage"))
        inputs = _object(usage.get("input_tokens_details"))
        outputs = _object(usage.get("output_tokens_details"))
        self._usage = {
            "input_tokens": _number(usage.get("input_tokens")),
            "cached_input_tokens": _number(inputs.get("cached_tokens")),
            "cache_write_input_tokens": _number(inputs.get("cache_write_tokens")),
            "output_tokens": _number(usage.get("output_tokens")),
            "reasoning_tokens": _number(outputs.get("reasoning_tokens")),
            "total_tokens": _number(usage.get("total_tokens")),
        }

    def attempt_finished(self) -> None:
        if not self._attempt_active:
            return
        self._attempt_active = False
        total_input = self._usage.get("input_tokens")
        cached_input = self._usage.get("cached_input_tokens")
        uncached_input = (
            total_input - cached_input
            if total_input is not None and cached_input is not None and cached_input <= total_input
            else None
        )
        cache_status = None
        if total_input is not None and cached_input is not None and cached_input <= total_input:
            if cached_input > 0:
                cache_status = "hit"
            elif total_input > 0:
                cache_status = "miss"
        self._emit(
            "upstream_attempt_finished",
            attempt=self._attempt,
            http_status=self._http_status,
            upstream_outcome=self._upstream_outcome,
            error_code=self._error_code,
            headers_ms=self._headers,
            first_event_ms=self._first_event,
            first_output_ms=self._first_output,
            duration_ms=int((time.monotonic() - self._attempt_started) * 1000),
            uncached_input_tokens=uncached_input,
            cache_status=cache_status,
            event_count=self._event_count,
            output_item_events=self._output_item_events,
            text_delta_events=self._text_delta_events,
            tool_argument_delta_events=self._tool_delta_events,
            output_messages=self._output_messages,
            output_tool_calls=self._output_tool_calls,
            output_reasoning_items=self._output_reasoning,
            output_items=self._output_items,
            incomplete_reason=self._incomplete_reason,
            response_service_tier=self._service_tier,
            cache_diagnostic_type=self._cache_diagnostic_type,
            cache_diagnostic_reason=self._cache_diagnostic_reason,
            cache_comparison_reusable_tokens=self._cache_comparison_reusable_tokens,
            cache_missed_tokens=self._cache_missed_tokens,
            **self._headers_info,
            **self._usage,
        )

    def refresh(self, outcome: str) -> None:
        self._emit("credential_refresh", attempt=self._attempt, outcome=outcome)

    def finish(self, outcome: str, *, message_id: str | None) -> None:
        if self._finished:
            return
        self._finished = True
        self._emit(
            "request_finished",
            outcome=outcome,
            attempts=self._attempt,
            claude_message_id=message_id,
            duration_ms=int((time.monotonic() - self._started) * 1000),
        )
