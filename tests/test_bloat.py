from pathlib import Path

import pytest

from agent_trace_viewer.cli import main
from agent_trace_viewer.render import bloat_table
from agent_trace_viewer.traces import Step, parse_step, read_steps, tool_bloat

EXAMPLE = Path(__file__).parents[1] / "examples" / "support-agent.jsonl"


def tool(name: str, result: str | None, kind: str = "tool") -> Step:
    return Step("t", kind, name, 10, result=result)


def test_a_json_result_is_stored_compactly_with_sorted_keys() -> None:
    step = parse_step(
        {
            "trace_id": "t",
            "kind": "tool",
            "name": "get_order",
            "latency_ms": 10,
            "result": {"b": 2, "a": [1, {"d": 4, "c": 3}]},
        }
    )

    assert step.result == '{"a":[1,{"c":3,"d":4}],"b":2}'


def test_a_text_result_is_kept_byte_for_byte() -> None:
    raw = {"trace_id": "t", "kind": "tool", "name": "n", "latency_ms": 1, "result": " a,  b \n"}

    assert parse_step(raw).result == " a,  b \n"  # whitespace is part of what the agent read


def test_a_step_without_a_result_has_none() -> None:
    assert (
        parse_step({"trace_id": "t", "kind": "tool", "name": "n", "latency_ms": 1}).result is None
    )


def test_repetition_is_measured_and_dense_text_recovers_nothing() -> None:
    repetitive = tool("search", '{"k":"v"},' * 400)
    dense = tool("hash", "9f2b1c")

    [search, hash_] = tool_bloat([repetitive, dense])

    assert search.ratio < 0.1  # 400 identical records pack away to almost nothing
    assert hash_.recoverable_bytes == 0  # six unique bytes, never negative
    assert hash_.ratio >= 1.0


def test_calls_group_by_tool_name_and_track_the_largest_result() -> None:
    steps = [tool("search", "x" * 100), tool("search", "y" * 900), tool("other", "z" * 10)]

    [search, other] = tool_bloat(steps)

    assert (search.name, search.calls) == ("search", 2)
    assert (search.total_bytes, search.largest_bytes) == (1000, 900)
    assert other.calls == 1


def test_model_steps_and_results_that_were_never_recorded_are_skipped() -> None:
    steps = [tool("llm", "a" * 500, kind="model"), tool("get_order", None), tool("ok", "b" * 200)]

    assert [b.name for b in tool_bloat(steps)] == ["ok"]


def test_no_results_at_all_is_an_empty_report_not_a_crash() -> None:
    assert tool_bloat([tool("get_order", None)]) == []


def test_an_empty_result_has_a_ratio_of_one() -> None:
    [empty] = tool_bloat([tool("ping", "")])

    assert (empty.total_bytes, empty.ratio, empty.recoverable_bytes) == (0, 1.0, 0)


def test_tools_are_ranked_by_recoverable_bytes_then_name() -> None:
    steps = [tool("small", "ab" * 50), tool("big", "ab" * 5000), tool("also", "ab" * 50)]

    assert [b.name for b in tool_bloat(steps)] == ["big", "also", "small"]


def test_the_table_shows_shares_and_falls_back_when_nothing_was_returned() -> None:
    assert "0 B" in bloat_table(tool_bloat([tool("ping", "")]))
    assert bloat_table(tool_bloat([tool("ping", "")])).splitlines()[1].endswith("-")

    rows = bloat_table(tool_bloat([tool("a", "xy" * 500), tool("b", "q")])).splitlines()
    assert rows[0].split() == [
        "tool",
        "calls",
        "returned",
        "largest",
        "packs",
        "to",
        "repetition",
        "share",
    ]
    assert rows[1].startswith("a") and rows[1].endswith("100%")


def test_the_bloat_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["bloat", str(EXAMPLE)]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split()[:3] == ["tool", "calls", "returned"]
    assert lines[1].startswith("search_products")  # the catalogue repeats most
    assert "get_order" not in "\n".join(lines)  # it failed, so it returned nothing


def test_the_bloat_command_explains_a_trace_with_no_results(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace = tmp_path / "bare.jsonl"
    trace.write_text('{"trace_id":"t","kind":"tool","name":"get_order","latency_ms":5}\n')

    assert main(["bloat", str(trace)]) == 1
    assert "has a 'result'" in capsys.readouterr().err


def test_a_lone_surrogate_in_a_result_is_measured_not_a_crash(tmp_path: Path) -> None:
    # A JSON \ud83d escape is half of a surrogate pair, which cannot be encoded as UTF-8.
    trace = tmp_path / "t.jsonl"
    trace.write_text(
        '{"trace_id": "a", "kind": "tool", "name": "cut\\ud83d", "latency_ms": 1,'
        ' "result": "truncated \\ud83d"}\n'
    )

    [step] = read_steps(trace)
    assert (step.name, step.result) == ("cut\ufffd", "truncated \ufffd")
    assert main(["bloat", str(trace)]) == 0
    assert main(["render", str(trace), "-o", str(tmp_path / "r.html")]) == 0
