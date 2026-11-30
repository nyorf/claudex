import hashlib
import hmac
import json
import re
from collections.abc import Iterator
from typing import Any

from claudex.observability.openai_trace import ToolResultSize

_TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]{1,128}\Z")


def tool_result_sizes(
    items: list[Any], key: bytes | None, session: str
) -> Iterator[ToolResultSize]:
    for index, item in enumerate(items):
        if not isinstance(item, dict) or item.get("type") != "function_call_output":
            continue
        name = item.get("name")
        name = name if isinstance(name, str) and _TOOL_NAME.fullmatch(name) else "other"
        call_id = item.get("call_id")
        output = item.get("output")
        digest = None
        if key and isinstance(call_id, str):
            digest = hmac.new(key, b"claudex-tool-result-v1:", hashlib.sha256)
            for value in (session, name, call_id):
                encoded = value.encode("utf-8")
                digest.update(len(encoded).to_bytes(8, "big"))
                digest.update(encoded)
        output_bytes = 0
        for chunk in json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).iterencode(output):
            encoded = chunk.encode("utf-8")
            output_bytes += len(encoded)
            if digest:
                digest.update(encoded)
        text_bytes, image_count = _content_size(output)
        yield {
            "input_item_index": index,
            "tool_name": name,
            "result_hmac": digest.hexdigest() if digest else None,
            "output_json_bytes": output_bytes,
            "text_utf8_bytes": text_bytes,
            "image_count": image_count,
            "estimated_text_tokens": (text_bytes + 3) // 4,
        }


def _content_size(output: Any) -> tuple[int, int]:
    if isinstance(output, str):
        return len(output.encode("utf-8")), 0
    if not isinstance(output, list):
        return 0, 0
    texts = (
        part.get("text")
        for part in output
        if isinstance(part, dict) and part.get("type") == "input_text"
    )
    text_bytes = sum(len(text.encode("utf-8")) for text in texts if isinstance(text, str))
    image_count = sum(
        1 for part in output if isinstance(part, dict) and part.get("type") == "input_image"
    )
    return text_bytes, image_count
