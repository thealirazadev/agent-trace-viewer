from decimal import Decimal
from pathlib import Path

import pytest

from agent_trace_viewer.traces import (
    Price,
    TraceError,
    parse_price,
    read_steps,
    summarise,
)

LINES = [
    '{"trace_id": "a", "kind": "model", "name": "m1", "latency_ms": 900,'
    ' "input_tokens": 1000000, "output_tokens": 100000}',
    '{"trace_id": "a", "kind": "tool", "name": "search", "latency_ms": 40}',
    "",
    '{"trace_id": "b", "kind": "tool", "name": "get_order", "latency_ms": 10, "error": "timeout"}',
]


def write(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


def test_steps_group_into_traces_with_totals(tmp_path: Path) -> None:
    [a, b] = summarise(read_steps(write(tmp_path, LINES)))

    assert (a.trace_id, a.model_calls, a.tool_calls, a.latency_ms) == ("a", 1, 1, 940)
    assert (b.errors, b.cost_usd) == (1, None)


def test_cost_needs_a_price_for_every_model(tmp_path: Path) -> None:
    steps = read_steps(write(tmp_path, LINES))

    [a, _] = summarise(steps, {"m1": Price(Decimal(3), Decimal(15))})
    [unpriced, _] = summarise(steps, {"other": Price(Decimal(3), Decimal(15))})

    assert a.cost_usd == Decimal("4.5")  # 1M in at $3 + 0.1M out at $15
    assert unpriced.cost_usd is None


def test_cached_input_is_priced_at_the_cached_rate(tmp_path: Path) -> None:
    line = (
        '{"trace_id": "a", "kind": "model", "name": "m1", "latency_ms": 1,'
        ' "input_tokens": 1000000, "cached_input_tokens": 800000, "output_tokens": 0}'
    )
    steps = read_steps(write(tmp_path, [line]))

    [cached] = summarise(steps, {"m1": Price(Decimal(3), Decimal(15), Decimal("0.3"))})
    [full] = summarise(steps, {"m1": Price(Decimal(3), Decimal(15))})

    assert cached.cost_usd == Decimal("0.84")  # 0.2M at $3 + 0.8M at $0.30
    assert full.cost_usd == Decimal(3)  # without a cached rate, every input token is full price


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ("not json", "invalid JSON"),
        ("[1]", "JSON object"),
        ('{"trace_id": "a", "kind": "agent", "name": "x", "latency_ms": 1}', "'kind'"),
        ('{"trace_id": "a", "kind": "tool", "name": "x", "latency_ms": -1}', "'latency_ms'"),
        ('{"trace_id": "a", "kind": "tool", "name": "x", "latency_ms": true}', "'latency_ms'"),
        ('{"kind": "tool", "name": "x", "latency_ms": 1}', "'trace_id'"),
        ('{"trace_id": "a", "kind": "tool", "name": "", "latency_ms": 1}', "'name'"),
        ('{"trace_id": "a", "kind": "tool", "name": "x", "latency_ms": 1, "detail": 3}', "detail"),
        ('{"trace_id": "a", "kind": "tool", "name": "x", "latency_ms": 1, "error": 5}', "'error'"),
        (
            '{"trace_id": "a", "kind": "model", "name": "x", "latency_ms": 1,'
            ' "input_tokens": 5, "cached_input_tokens": 6}',
            "cannot exceed",
        ),
    ],
)
def test_bad_lines_fail_with_their_line_number(tmp_path: Path, line: str, reason: str) -> None:
    path = write(tmp_path, [LINES[1], line])

    with pytest.raises(TraceError, match=rf":2: .*{reason}"):
        read_steps(path)


def test_numeric_trace_ids_are_accepted(tmp_path: Path) -> None:
    [step] = read_steps(
        write(tmp_path, ['{"trace_id": 7, "kind": "tool", "name": "x", "latency_ms": 1}'])
    )
    assert step.trace_id == "7"


def test_parse_price() -> None:
    assert parse_price("claude=3,15") == ("claude", Price(Decimal(3), Decimal(15)))
    assert parse_price("claude=3,15,0.3") == (
        "claude",
        Price(Decimal(3), Decimal(15), Decimal("0.3")),
    )
    for bad in (
        "claude",
        "=3,15",
        "claude=3",
        "claude=a,b",
        "claude=-1,2",
        "claude=nan,1",
        "claude=3,inf",
        "claude=3,15,-1",
        "claude=3,15,0.3,1",
    ):
        with pytest.raises(TraceError):
            parse_price(bad)


def test_null_error_means_no_error(tmp_path: Path) -> None:
    # Shopwright's export emits "error": null for steps that succeeded.
    line = '{"trace_id": "a", "kind": "tool", "name": "x", "latency_ms": 1, "error": null}'
    [step] = read_steps(write(tmp_path, [line]))
    assert step.error is None


def test_empty_error_means_no_error(tmp_path: Path) -> None:
    line = '{"trace_id": "a", "kind": "tool", "name": "x", "latency_ms": 1, "error": ""}'
    [step] = read_steps(write(tmp_path, [line]))
    assert step.error is None
    assert summarise([step])[0].errors == 0


def test_a_byte_order_mark_is_ignored(tmp_path: Path) -> None:
    # Windows PowerShell 5.1 writes one with `Out-File -Encoding utf8`.
    path = tmp_path / "bom.jsonl"
    path.write_bytes(b"\xef\xbb\xbf" + LINES[1].encode() + b"\n")

    [step] = read_steps(path)

    assert step.name == "search"


def test_a_file_that_is_not_utf8_fails_with_its_name(tmp_path: Path) -> None:
    path = tmp_path / "latin1.jsonl"
    path.write_bytes(LINES[1].replace("search", "b\xfcsqueda").encode("latin-1") + b"\n")

    with pytest.raises(TraceError, match=r"latin1\.jsonl: not UTF-8 text"):
        read_steps(path)


def test_line_separators_inside_json_strings_do_not_split_a_line(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    line = (
        '{"trace_id": "a", "kind": "tool", "name": "x", "latency_ms": 1, "result": "a\u2028b\x85c"}'
    )
    path.write_text(line + "\r\n" + line + "\n", encoding="utf-8")

    steps = read_steps(path)

    assert [s.result for s in steps] == ["a\u2028b\x85c", "a\u2028b\x85c"]


def test_deeply_nested_json_fails_with_the_line_not_a_traceback(tmp_path: Path) -> None:
    nested = '{"trace_id": "a", "kind": "tool", "name": "t", "latency_ms": 1, "detail": {"x": '
    path = write(tmp_path, [LINES[0], nested + "[" * 100_000])

    with pytest.raises(TraceError, match=r"t\.jsonl:2: JSON nested too deeply"):
        read_steps(path)
