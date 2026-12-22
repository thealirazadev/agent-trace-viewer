import json
from pathlib import Path
from typing import Any

import pytest

from agent_trace_viewer.cli import main
from agent_trace_viewer.otel import trace_hex
from agent_trace_viewer.traces import TraceError, read_steps, summarise

EXAMPLE = Path(__file__).parents[1] / "examples" / "otel-export.json"


def span(
    name: str, attrs: dict[str, Any], start: int, end: int, trace: str = "ab" * 16, **extra: Any
) -> dict[str, Any]:
    values = []
    for key, value in attrs.items():
        if isinstance(value, int):
            values.append({"key": key, "value": {"intValue": str(value)}})
        else:
            values.append({"key": key, "value": {"stringValue": value}})
    return {
        "traceId": trace,
        "name": name,
        "startTimeUnixNano": str(start),
        "endTimeUnixNano": str(end),
        "attributes": values,
        **extra,
    }


def export(*spans: dict[str, Any]) -> str:
    return json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": list(spans)}]}]})


def test_a_real_sdk_export_becomes_steps(tmp_path: Path) -> None:
    steps = read_steps(EXAMPLE)

    assert [(s.kind, s.name) for s in steps] == [
        ("model", "claude-sonnet-5-5"),
        ("tool", "get_order"),
    ] * 2
    assert all(len(s.trace_id) == 32 for s in steps)
    assert steps[0].input_tokens == 1200 and steps[0].output_tokens == 80
    assert steps[0].detail["finish_reasons"] == ["tool_use"]
    assert steps[3].error == "Shopify timed out"
    assert steps[3].detail["tool_call_id"] == "toolu_1"
    summaries = summarise(steps)
    assert [s.errors for s in summaries] == [0, 1]


def test_collector_jsonl_with_hex_ids_and_unrelated_spans(tmp_path: Path) -> None:
    path = tmp_path / "traces.jsonl"
    first = export(
        span(
            "chat",
            {
                "gen_ai.operation.name": "chat",
                "gen_ai.request.model": "m",
                "gen_ai.response.model": "m-2026",
                "gen_ai.usage.input_tokens": 7,
                "gen_ai.usage.cache_read.input_tokens": 5,
            },
            2_000_000,
            7_000_000,
        ),
        span("GET /", {"http.method": "GET"}, 0, 1),
    )
    second = export(
        span(
            "tool",
            {"gen_ai.tool.name": "search"},
            1_000_000,
            3_000_000,
            trace="CD" * 16,
            status={"code": "STATUS_CODE_ERROR"},
        ),
    )
    path.write_text(first + "\n\n" + second + "\n")

    steps = read_steps(path)

    assert [(s.trace_id, s.kind, s.name, s.latency_ms) for s in steps] == [
        ("cd" * 16, "tool", "search", 2),
        ("ab" * 16, "model", "m-2026", 5),
    ]
    assert steps[0].error == "error"
    assert steps[1].input_tokens == 7 and steps[1].output_tokens == 0
    assert steps[1].cached_input_tokens == 5


def test_bad_otlp_input_is_reported(tmp_path: Path) -> None:
    broken = tmp_path / "broken.jsonl"
    broken.write_text(export() + "\n{not json\n")
    with pytest.raises(TraceError, match=r"broken\.jsonl:2"):
        read_steps(broken)

    no_time = tmp_path / "no_time.json"
    no_time.write_text(
        export(
            {
                "name": "chat",
                "traceId": "x",
                "attributes": [{"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}}],
            }
        )
    )
    with pytest.raises(TraceError, match="timestamps"):
        read_steps(no_time)

    not_an_object = tmp_path / "list.jsonl"
    not_an_object.write_text(export() + '\n["resourceSpans"]\n')
    with pytest.raises(TraceError, match=r"list\.jsonl:2: an OTLP export must be a JSON object"):
        read_steps(not_an_object)


@pytest.mark.parametrize(
    "body",
    [
        '{"resourceSpans": "none"}',
        '{"resourceSpans": [{"scopeSpans": [{"spans": [7]}]}]}',
        '{"resourceSpans": [{"scopeSpans": [{"spans": [{"attributes": ["oops"]}]}]}]}',
        '{"resourceSpans": [{"scopeSpans": [{"spans": [{"attributes":'
        ' [{"key": "gen_ai.usage.input_tokens", "value": {"intValue": "many"}}]}]}]}]}',
        '{"resourceSpans": [{"scopeSpans": [{"spans": [{"attributes":'
        ' [{"key": ["gen_ai.tool.name"], "value": {"stringValue": "search"}}]}]}]}]}',
        export(span("chat m", {"gen_ai.operation.name": "chat"}, 1, 2_000_001, status="ERROR")),
    ],
)
def test_malformed_otlp_shapes_are_reported_not_raised(tmp_path: Path, body: str) -> None:
    path = tmp_path / "odd.json"
    path.write_text(body)

    with pytest.raises(TraceError, match=r"odd\.json"):
        read_steps(path)


def test_trace_ids_are_shown_as_hex() -> None:
    assert trace_hex("AB" * 16) == "ab" * 16
    assert trace_hex("+tXvLU5caH6VzqT2PbXcWg==") == "fad5ef2d4e5c687e95cea4f63db5dc5a"
    assert trace_hex("conv-1") == "conv-1"
    assert trace_hex("YWJj") == "YWJj"  # valid base64, but not a 16-byte id


def test_the_cli_reads_otlp_files(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["summary", str(EXAMPLE)]) == 0
    assert "fad5ef2d4e5c687e95cea4f63db5dc5a" in capsys.readouterr().out


def test_tool_results_and_embedding_calls_are_read(tmp_path: Path) -> None:
    path = tmp_path / "export.json"
    path.write_text(
        export(
            span(
                "embeddings m",
                {
                    "gen_ai.operation.name": "embeddings",
                    "gen_ai.request.model": "embed-1",
                    "gen_ai.usage.input_tokens": 12,
                },
                0,
                2_000_000,
            ),
            span(
                "execute_tool search",
                {
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.tool.name": "search",
                    "gen_ai.tool.call.result": '{"hits": []}',
                },
                3_000_000,
                4_000_000,
            ),
        )
    )

    model, tool = read_steps(path)

    assert (model.kind, model.name, model.input_tokens) == ("model", "embed-1", 12)
    assert (tool.kind, tool.result) == ("tool", '{"hits": []}')


def test_collector_lines_keep_line_separators_inside_strings(tmp_path: Path) -> None:
    path = tmp_path / "traces.jsonl"
    tool = span("tool", {"gen_ai.tool.name": "read", "gen_ai.tool.call.result": "a\u2028b"}, 0, 1)
    line = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [tool]}]}]}, ensure_ascii=False)
    path.write_text(line + "\n" + line + "\n", encoding="utf-8")

    assert [s.result for s in read_steps(path)] == ["a\u2028b", "a\u2028b"]


def test_a_jsonl_step_carrying_an_otlp_payload_is_still_read_as_jsonl(tmp_path: Path) -> None:
    trace = tmp_path / "t.jsonl"
    step = {
        "trace_id": "a",
        "kind": "tool",
        "name": "export_spans",
        "latency_ms": 3,
        "result": {"resourceSpans": []},
    }
    trace.write_text(json.dumps(step) + "\n")

    [parsed] = read_steps(trace)
    assert (parsed.name, parsed.result) == ("export_spans", '{"resourceSpans":[]}')


def test_deeply_nested_otlp_line_fails_with_the_line(tmp_path: Path) -> None:
    path = tmp_path / "otel.jsonl"
    path.write_text(export() + '\n{"resourceSpans": ' + "[" * 100_000 + "\n")

    with pytest.raises(TraceError, match=r"otel\.jsonl:2: JSON nested too deeply"):
        read_steps(path)


def test_a_boolean_token_attribute_counts_as_no_tokens(tmp_path: Path) -> None:
    chat = span("chat m", {"gen_ai.operation.name": "chat"}, 1, 2_000_001)
    chat["attributes"].append({"key": "gen_ai.usage.input_tokens", "value": {"boolValue": True}})
    path = tmp_path / "otel.json"
    path.write_text(export(chat))

    [step] = read_steps(path)
    assert step.input_tokens == 0
