import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from agent_trace_viewer.cli import main
from agent_trace_viewer.traces import Price, RunTotals, Step, compare_steps, summarise


def write(path: Path, *steps: dict[str, Any]) -> Path:
    path.write_text("".join(json.dumps(s) + "\n" for s in steps))
    return path


def model(trace: str, ms: int, tokens: int) -> dict[str, Any]:
    return {
        "trace_id": trace,
        "kind": "model",
        "name": "m",
        "latency_ms": ms,
        "input_tokens": tokens,
        "output_tokens": 0,
    }


def tool(trace: str, name: str, ms: int) -> dict[str, Any]:
    return {"trace_id": trace, "kind": "tool", "name": name, "latency_ms": ms}


def test_changes_cover_both_runs_and_rank_by_p95_change() -> None:
    before = [Step("a", "tool", "search", 100), Step("a", "tool", "old", 50)]
    after = [Step("a", "tool", "search", 700), Step("a", "tool", "new", 20)]

    changes = compare_steps(before, after)

    assert [(c.name, c.p95_delta_ms) for c in changes] == [
        ("search", 600),
        ("old", -50),
        ("new", 20),
    ]
    assert changes[1].after is None and changes[2].before is None


def test_totals_are_per_trace_and_cost_needs_every_trace_priced() -> None:
    steps = [Step("a", "model", "m", 1, input_tokens=10), Step("b", "model", "x", 1, 30)]

    partly_priced = RunTotals.of(summarise(steps, {"m": Price(Decimal(1), Decimal(1))}))

    assert (partly_priced.traces, partly_priced.tokens, partly_priced.cost_usd) == (2, 5, None)


def test_diff_command_fails_when_tokens_per_trace_grow_past_the_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = write(tmp_path / "b.jsonl", model("1", 100, 1000), model("2", 100, 1000))
    after = write(tmp_path / "a.jsonl", model("1", 120, 1300), tool("1", "search", 40))

    assert main(["diff", str(before), str(after)]) == 0
    assert main(["diff", str(before), str(after), "--max-increase", "50"]) == 0
    assert main(["diff", str(before), str(after), "--max-increase", "20"]) == 1

    out, err = capsys.readouterr()
    assert "tokens/trace 1,000 -> 1,300 (+30%)" in out
    assert "search (new)" in out
    assert "tokens per trace grew 30%, over 20%" in err


def test_diff_reports_an_unreadable_baseline(tmp_path: Path) -> None:
    after = write(tmp_path / "a.jsonl", model("1", 1, 1))

    assert main(["diff", str(tmp_path / "missing.jsonl"), str(after)]) == 2


def test_cost_gate_fails_when_a_run_uses_a_model_without_a_price(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = write(tmp_path / "b.jsonl", model("1", 100, 1000))
    switched = {**model("1", 100, 1000), "name": "bigger"}
    after = write(tmp_path / "a.jsonl", switched)
    gate = ["--price", "m=1,1", "diff", str(before), str(after), "--max-increase", "10"]

    assert main(gate) == 1
    assert "cost per trace cannot be compared: no --price for bigger" in capsys.readouterr().err
    # Without --price the gate is on tokens alone, as before.
    assert main(["diff", str(before), str(after), "--max-increase", "10"]) == 0


def test_diff_fails_when_the_baseline_has_no_steps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A baseline that failed to export must not let every change through the gate.
    before = tmp_path / "b.jsonl"
    before.write_text("")
    after = write(tmp_path / "a.jsonl", model("1", 100, 5000))

    assert main(["diff", str(before), str(after), "--max-increase", "10"]) == 1
    assert "b.jsonl has no steps" in capsys.readouterr().err


def test_gate_fails_when_spend_grows_from_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A local model priced at zero swapped for a paid one is the change the gate exists for.
    before = write(tmp_path / "b.jsonl", {**model("1", 100, 1000), "name": "local"})
    after = write(tmp_path / "a.jsonl", {**model("1", 100, 1000), "name": "hosted"})
    prices = ["--price", "local=0,0", "--price", "hosted=3,15"]

    assert main([*prices, "diff", str(before), str(after), "--max-increase", "10"]) == 1
    assert "cost per trace grew from $0.0000 to $0.0030, over 10%" in capsys.readouterr().err
    # Zero to zero is no growth.
    free = ["--price", "local=0,0", "--price", "hosted=0,0"]
    assert main([*free, "diff", str(before), str(after), "--max-increase", "10"]) == 0


@pytest.mark.parametrize("limit", ["nan", "inf", "-inf"])
def test_diff_refuses_a_limit_that_is_not_a_finite_number(tmp_path: Path, limit: str) -> None:
    before = write(tmp_path / "b.jsonl", model("1", 100, 1000))
    after = write(tmp_path / "a.jsonl", model("1", 100, 5000))

    with pytest.raises(SystemExit) as exit_info:
        main(["diff", str(before), str(after), "--max-increase", limit])
    assert exit_info.value.code == 2
