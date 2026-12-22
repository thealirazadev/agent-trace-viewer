"""Parse trace JSONL (docs/decisions.md, decision 1) and summarise each trace."""

import json
import math
import re
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

KINDS = ("model", "tool")
MTOK = Decimal(1_000_000)


class TraceError(ValueError):
    pass


@dataclass(frozen=True)
class Step:
    trace_id: str
    kind: str
    name: str
    latency_ms: int
    turn: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    """The part of input_tokens served from the provider's prompt cache."""
    error: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    result: str | None = None
    """What the step returned, as text. Non-string JSON is stored compactly, keys sorted."""


@dataclass(frozen=True)
class Price:
    """USD per million tokens. Cached input costs the full input rate unless a rate is given."""

    input: Decimal
    output: Decimal
    cached: Decimal | None = None


@dataclass
class Summary:
    trace_id: str
    steps: list[Step]
    model_calls: int = 0
    tool_calls: int = 0
    errors: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    cost_usd: Decimal | None = None


def _int(raw: Mapping[str, Any], key: str, default: int | None = None) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TraceError(f"'{key}' must be a non-negative integer")
    return value


def _str(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise TraceError(f"'{key}' must be a non-empty string")
    return value


# JSON can spell half of a surrogate pair ("\ud83d" with its partner cut off, as a tool that
# truncates text by UTF-16 units writes). Python decodes it to a str that cannot be encoded
# as UTF-8, so bloat and the HTML report would crash on it; it becomes U+FFFD instead.
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def clean_text(value: Any) -> Any:
    """Decoded JSON with every lone surrogate in its strings (keys too) replaced by U+FFFD."""
    if isinstance(value, str):
        return _LONE_SURROGATE.sub("\ufffd", value)
    if isinstance(value, list):
        return [clean_text(item) for item in value]
    if isinstance(value, dict):
        return {clean_text(key): clean_text(item) for key, item in value.items()}
    return value


def result_text(value: Any) -> str | None:
    """A step result as text. Already-text results are left byte for byte as the agent saw them."""
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def parse_step(raw: Any) -> Step:
    if not isinstance(raw, dict):
        raise TraceError("each line must be a JSON object")
    kind = _str(raw, "kind")
    if kind not in KINDS:
        raise TraceError(f"'kind' must be one of {', '.join(KINDS)}, not '{kind}'")
    error = raw.get("error")
    if error is not None and not isinstance(error, str):
        raise TraceError("'error' must be a string")
    detail = raw.get("detail", {})
    if not isinstance(detail, dict):
        raise TraceError("'detail' must be an object")
    trace_id = raw.get("trace_id")
    if isinstance(trace_id, int) and not isinstance(trace_id, bool):
        raw = {**raw, "trace_id": str(trace_id)}  # numeric ids, such as eval case numbers
    input_tokens = _int(raw, "input_tokens", 0)
    cached = _int(raw, "cached_input_tokens", 0)
    if cached > input_tokens:
        raise TraceError("'cached_input_tokens' cannot exceed 'input_tokens'")
    return Step(
        trace_id=_str(raw, "trace_id"),
        kind=kind,
        name=_str(raw, "name"),
        latency_ms=_int(raw, "latency_ms"),
        turn=_int(raw, "turn", 0),
        input_tokens=input_tokens,
        output_tokens=_int(raw, "output_tokens", 0),
        cached_input_tokens=cached,
        error=error or None,
        detail=detail,
        result=result_text(raw.get("result")),
    )


def read_steps(path: Path) -> list[Step]:
    """Every step in the file, in order. A bad line fails with ``path:line: reason``.

    OpenTelemetry OTLP/JSON exports are detected and read with ``otel.read_otlp``.
    """
    try:
        # utf-8-sig also drops a byte order mark, which Windows PowerShell 5.1 writes.
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise TraceError(f"{path}: not UTF-8 text (bad byte at offset {exc.start})") from exc
    from agent_trace_viewer import otel  # imports Step from here

    if otel.looks_like_otlp(text):
        return otel.read_otlp(path, text)
    steps = []
    # Split on newlines only: str.splitlines also breaks at U+2028 and NEL, which JSON allows
    # unescaped inside strings, so a tool result containing one would become two bad lines.
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            steps.append(parse_step(clean_text(json.loads(line))))
        except json.JSONDecodeError as exc:
            raise TraceError(f"{path}:{number}: invalid JSON ({exc.msg})") from exc
        except RecursionError as exc:
            raise TraceError(f"{path}:{number}: JSON nested too deeply to read") from exc
        except TraceError as exc:
            raise TraceError(f"{path}:{number}: {exc}") from exc
    return steps


def summarise(steps: Iterable[Step], prices: Mapping[str, Price] | None = None) -> list[Summary]:
    """One summary per trace, in first-seen order. Cost needs a price for every model used."""
    by_trace: dict[str, Summary] = {}
    for step in steps:
        summary = by_trace.setdefault(step.trace_id, Summary(step.trace_id, []))
        summary.steps.append(step)
        summary.model_calls += step.kind == "model"
        summary.tool_calls += step.kind == "tool"
        summary.errors += step.error is not None
        summary.input_tokens += step.input_tokens
        summary.output_tokens += step.output_tokens
        summary.latency_ms += step.latency_ms
    if prices:
        for summary in by_trace.values():
            summary.cost_usd = trace_cost(summary.steps, prices)
    return list(by_trace.values())


@dataclass(frozen=True)
class StepStats:
    kind: str
    name: str
    calls: int
    errors: int
    p50_ms: int
    p95_ms: int
    max_ms: int
    input_tokens: int
    output_tokens: int


def percentile(sorted_values: list[int], fraction: float) -> int:
    """Nearest-rank percentile: a value that actually occurred, never an interpolation."""
    if not sorted_values:
        return 0
    rank = max(1, math.ceil(fraction * len(sorted_values)))
    return sorted_values[rank - 1]


def step_stats(steps: Iterable[Step]) -> list[StepStats]:
    """Per model and tool name across every trace, slowest p95 first."""
    groups: dict[tuple[str, str], list[Step]] = {}
    for step in steps:
        groups.setdefault((step.kind, step.name), []).append(step)
    stats = []
    for (kind, name), group in groups.items():
        latencies = sorted(s.latency_ms for s in group)
        stats.append(
            StepStats(
                kind,
                name,
                len(group),
                sum(s.error is not None for s in group),
                percentile(latencies, 0.5),
                percentile(latencies, 0.95),
                latencies[-1],
                sum(s.input_tokens for s in group),
                sum(s.output_tokens for s in group),
            )
        )
    return sorted(stats, key=lambda s: (-s.p95_ms, s.kind, s.name))


@dataclass(frozen=True)
class RunTotals:
    """Per-trace averages, so runs over different numbers of traces stay comparable."""

    traces: int
    tokens: float
    cost_usd: Decimal | None

    @classmethod
    def of(cls, summaries: list[Summary]) -> "RunTotals":
        count = len(summaries) or 1
        costs = [s.cost_usd for s in summaries if s.cost_usd is not None]
        cost = sum(costs, Decimal(0)) / count if len(costs) == len(summaries) else None
        tokens = sum(s.input_tokens + s.output_tokens for s in summaries) / count
        return cls(len(summaries), tokens, cost)


@dataclass(frozen=True)
class StepChange:
    """One model or tool name in two runs; ``None`` on the side where it never ran."""

    kind: str
    name: str
    before: StepStats | None
    after: StepStats | None

    @property
    def p95_delta_ms(self) -> int:
        return (self.after.p95_ms if self.after else 0) - (self.before.p95_ms if self.before else 0)


def compare_steps(before: Iterable[Step], after: Iterable[Step]) -> list[StepChange]:
    """Every step name in either run, biggest p95 change first (new and removed steps count
    their whole p95)."""
    old = {(s.kind, s.name): s for s in step_stats(before)}
    new = {(s.kind, s.name): s for s in step_stats(after)}
    changes = [
        StepChange(kind, name, old.get((kind, name)), new.get((kind, name)))
        for kind, name in dict.fromkeys([*new, *old])
    ]
    return sorted(changes, key=lambda c: (-abs(c.p95_delta_ms), c.kind, c.name))


def growth(before: float | Decimal, after: float | Decimal) -> float | None:
    """Relative change, or None when there is no base to compare against."""
    if not before:
        return None
    return float(after) / float(before) - 1


@dataclass(frozen=True)
class ToolBloat:
    """How much of one tool's returned text is repetition."""

    name: str
    calls: int
    total_bytes: int
    largest_bytes: int
    packed_bytes: int

    @property
    def recoverable_bytes(self) -> int:
        """Bytes that are repetition. Never negative: a dense result recovers nothing."""
        return max(self.total_bytes - self.packed_bytes, 0)

    @property
    def ratio(self) -> float:
        """Packed size as a fraction of real size. Low means the text repeats itself."""
        return self.packed_bytes / self.total_bytes if self.total_bytes else 1.0


def _packed_size(payload: bytes) -> int:
    """Raw deflate, so the measurement is repetition rather than container overhead."""
    deflate = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
    return len(deflate.compress(payload) + deflate.flush())


def tool_bloat(steps: Iterable[Step]) -> list[ToolBloat]:
    """Per tool name, most recoverable bytes first. Steps without a ``result`` are skipped.

    Each result is packed on its own, because a trimmer sees one result at a time; packing them
    together would also count repetition *between* calls, which only a cache can recover.
    """
    payloads: dict[str, list[bytes]] = {}
    for step in steps:
        if step.kind == "tool" and step.result is not None:
            payloads.setdefault(step.name, []).append(step.result.encode("utf-8"))
    bloat = [
        ToolBloat(
            name,
            len(group),
            sum(len(p) for p in group),
            max(len(p) for p in group),
            sum(_packed_size(p) for p in group),
        )
        for name, group in payloads.items()
    ]
    return sorted(bloat, key=lambda b: (-b.recoverable_bytes, b.name))


def trace_cost(steps: Iterable[Step], prices: Mapping[str, Price]) -> Decimal | None:
    total = Decimal(0)
    for step in steps:
        if step.kind != "model":
            continue
        price = prices.get(step.name)
        if price is None:
            return None  # an unpriced model makes the total wrong, so show none
        cached = price.input if price.cached is None else price.cached
        fresh = step.input_tokens - step.cached_input_tokens
        total += (
            fresh * price.input
            + step.cached_input_tokens * cached
            + step.output_tokens * price.output
        ) / MTOK
    return total


def unpriced_models(steps: Iterable[Step], prices: Mapping[str, Price]) -> list[str]:
    """Model names with no price, in first-seen order: each one leaves its trace without a cost."""
    return list(dict.fromkeys(s.name for s in steps if s.kind == "model" and s.name not in prices))


def parse_price(text: str) -> tuple[str, Price]:
    """``MODEL=IN,OUT[,CACHED]`` in USD per million tokens."""
    model, _, rates = text.partition("=")
    parts = rates.split(",")
    if not model or len(parts) not in (2, 3):
        raise TraceError(f"price '{text}' must look like MODEL=IN,OUT or MODEL=IN,OUT,CACHED")
    try:
        values = [Decimal(part) for part in parts]
    except ArithmeticError as exc:
        raise TraceError(f"price '{text}' has a rate that is not a number") from exc
    if not all(value.is_finite() for value in values):
        raise TraceError(f"price '{text}' has a rate that is not a number")
    if any(value < 0 for value in values):
        raise TraceError(f"price '{text}' has a negative rate")
    return model, Price(*values)
