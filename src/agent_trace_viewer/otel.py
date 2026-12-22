"""Read OpenTelemetry traces exported as OTLP/JSON, following the GenAI semantic conventions.

Accepts what the OpenTelemetry Collector's file exporter writes (one ExportTraceServiceRequest
per line) or a single pretty-printed export. Model calls and tool executions become steps;
every other span (agent wrappers, HTTP, database) is skipped.
"""

import base64
import binascii
import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from agent_trace_viewer.traces import Step, TraceError, clean_text, result_text

# Embedding calls are billed per input token, so they belong in cost and latency too.
MODEL_OPERATIONS = {"chat", "text_completion", "generate_content", "completion", "embeddings"}
TOOL_OPERATIONS = {"execute_tool"}
STATUS_ERROR = (2, "STATUS_CODE_ERROR")


_HEX_ID = re.compile(r"[0-9a-fA-F]{32}")


def trace_hex(raw: str) -> str:
    """OTLP/JSON writes ids as hex; protobuf's generic JSON mapping writes base64. Show hex."""
    if _HEX_ID.fullmatch(raw):
        return raw.lower()
    try:
        decoded = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return raw
    return decoded.hex() if len(decoded) == 16 else raw


def looks_like_otlp(text: str) -> bool:
    """True when the first JSON value in the file is an export with a top-level resourceSpans.

    Looking for the key anywhere would misread a JSONL trace whose first step happens to carry
    an OTLP payload in its ``detail`` or ``result`` (an agent that debugs telemetry, say).
    """
    try:
        first, _ = json.JSONDecoder().raw_decode(text.lstrip())
    except (json.JSONDecodeError, RecursionError):
        return False
    return isinstance(first, dict) and "resourceSpans" in first


def _value(raw: Mapping[str, Any]) -> Any:
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in raw:
            return raw[key]
    if "intValue" in raw:
        try:
            return int(raw["intValue"])  # OTLP/JSON encodes 64-bit integers as strings
        except (TypeError, ValueError) as exc:
            raise TraceError(f"intValue {raw['intValue']!r} is not an integer") from exc
    if "arrayValue" in raw:
        values = _object(raw["arrayValue"], "arrayValue").get("values")
        return [_value(_object(item, "array value")) for item in _items(values, "values")]
    return None


def _object(value: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise TraceError(f"each {what} must be a JSON object")
    return value


def _items(value: Any, what: str) -> list[Any]:
    """A repeated OTLP field: absent means empty, anything but a list is malformed."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise TraceError(f"'{what}' must be a list")
    return value


def _attributes(span: Mapping[str, Any]) -> dict[str, Any]:
    attributes = {}
    for item in _items(span.get("attributes"), "attributes"):
        attribute = _object(item, "attribute")
        if "key" in attribute:
            if not isinstance(attribute["key"], str):
                raise TraceError("each attribute 'key' must be a string")
            attributes[attribute["key"]] = _value(_object(attribute.get("value") or {}, "value"))
    return attributes


def _export(value: Any, where: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise TraceError(f"{where}: an OTLP export must be a JSON object")
    return value


def _requests(text: str, path: Path) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Each export with where it came from (``path`` or ``path:line``) for error messages."""
    stripped = text.strip()
    try:
        whole = json.loads(stripped)
    except (json.JSONDecodeError, RecursionError):
        pass
    else:
        yield str(path), _export(clean_text(whole), str(path))
        return
    for number, line in enumerate(text.split("\n"), start=1):  # not splitlines: see read_steps
        if line.strip():
            try:
                request = json.loads(line)
            except json.JSONDecodeError as exc:
                raise TraceError(f"{path}:{number}: invalid JSON ({exc.msg})") from exc
            except RecursionError as exc:
                raise TraceError(f"{path}:{number}: JSON nested too deeply to read") from exc
            yield f"{path}:{number}", _export(clean_text(request), f"{path}:{number}")


def _tokens(attrs: Mapping[str, Any], key: str) -> int:
    """A usage count, or 0. A boolValue is no count, though Python's True is the int 1."""
    value = attrs.get(key, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _step(span: Mapping[str, Any]) -> tuple[int, Step] | None:
    attrs = _attributes(span)
    operation = attrs.get("gen_ai.operation.name")
    if operation in TOOL_OPERATIONS or (operation is None and "gen_ai.tool.name" in attrs):
        kind, name = "tool", attrs.get("gen_ai.tool.name") or span.get("name")
    elif operation in MODEL_OPERATIONS:
        kind = "model"
        name = attrs.get("gen_ai.response.model") or attrs.get("gen_ai.request.model")
    else:
        return None
    try:
        start, end = int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])
        trace_id = trace_hex(str(span["traceId"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise TraceError(f"span {span.get('name')!r} lacks traceId or timestamps") from exc
    status = _object(span.get("status") or {}, "status")
    error = None
    if status.get("code") in STATUS_ERROR:
        error = status.get("message") or attrs.get("error.type") or "error"
    detail = {"span": span.get("name"), "operation": operation}
    if "gen_ai.tool.call.id" in attrs:
        detail["tool_call_id"] = attrs["gen_ai.tool.call.id"]
    if "gen_ai.response.finish_reasons" in attrs:
        detail["finish_reasons"] = attrs["gen_ai.response.finish_reasons"]
    result = attrs.get("gen_ai.tool.call.result") if kind == "tool" else None
    input_tokens = _tokens(attrs, "gen_ai.usage.input_tokens")
    return start, Step(
        trace_id=trace_id,
        kind=kind,
        name=str(name or "unknown"),
        latency_ms=max(0, round((end - start) / 1_000_000)),
        input_tokens=input_tokens,
        output_tokens=_tokens(attrs, "gen_ai.usage.output_tokens"),
        cached_input_tokens=min(
            _tokens(attrs, "gen_ai.usage.cache_read.input_tokens"), input_tokens
        ),
        error=str(error) if error else None,
        detail={k: v for k, v in detail.items() if v is not None},
        result=result_text(result),
    )


def read_otlp(path: Path, text: str) -> list[Step]:
    """Steps from every GenAI span, ordered by trace (first seen) and then start time."""
    found: list[tuple[int, int, Step]] = []
    for where, request in _requests(text, path):
        try:
            for resource in _items(request.get("resourceSpans"), "resourceSpans"):
                scopes = _object(resource, "resource span").get("scopeSpans")
                for scope in _items(scopes, "scopeSpans"):
                    for span in _items(_object(scope, "scope span").get("spans"), "spans"):
                        parsed = _step(_object(span, "span"))
                        if parsed is not None:
                            found.append((parsed[0], len(found), parsed[1]))
        except TraceError as exc:
            raise TraceError(f"{where}: {exc}") from exc
    order: dict[str, int] = {}
    for _start, _, first in sorted(found, key=lambda item: (item[0], item[1])):
        order.setdefault(first.trace_id, len(order))
    found.sort(key=lambda item: (order[item[2].trace_id], item[0], item[1]))
    return [step for _, _, step in found]
