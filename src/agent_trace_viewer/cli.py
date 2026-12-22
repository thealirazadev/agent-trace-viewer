"""``atv summary FILE`` prints a table per trace, ``atv stats FILE`` per step name,
``atv bloat FILE`` shows how much of each tool's output is repetition,
``atv diff BEFORE AFTER`` compares two runs, and ``atv render FILE -o report.html`` writes a
report."""

import argparse
import io
import math
import sys
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path

from agent_trace_viewer.render import (
    bloat_table,
    diff_table,
    diff_totals,
    html,
    stats_table,
    table,
)
from agent_trace_viewer.traces import (
    Price,
    RunTotals,
    Summary,
    TraceError,
    compare_steps,
    growth,
    parse_price,
    read_steps,
    step_stats,
    summarise,
    tool_bloat,
    unpriced_models,
)


def _limit(text: str) -> float:
    """A finite percentage. NaN compares false against everything, so it would pass any run."""
    value = float(text)
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"'{text}' is not a finite percentage")
    return value


def _escape_unencodable_output() -> None:
    """Print what the terminal cannot encode as escapes instead of crashing.

    On Windows, output piped to a file or a CI log is encoded with the ANSI code page, so a
    trace id or tool name outside it (CJK, emoji) raised UnicodeEncodeError mid-table.
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


def main(argv: Sequence[str] | None = None) -> int:
    _escape_unencodable_output()
    parser = argparse.ArgumentParser(prog="atv", description=__doc__)
    parser.add_argument(
        "--price",
        action="append",
        default=[],
        metavar="MODEL=IN,OUT",
        help="USD per million input and output tokens for a model; repeat per model",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    summary = sub.add_parser("summary", help="print one line per trace")
    summary.add_argument("file", type=Path)
    stats = sub.add_parser("stats", help="latency percentiles and errors per model and tool")
    stats.add_argument("file", type=Path)
    bloat = sub.add_parser("bloat", help="how much of each tool's returned text is repetition")
    bloat.add_argument("file", type=Path)
    diff = sub.add_parser("diff", help="compare two runs step by step")
    diff.add_argument("before", type=Path)
    diff.add_argument("file", type=Path, metavar="after")
    diff.add_argument(
        "--max-increase",
        type=_limit,
        metavar="PCT",
        help="exit 1 when tokens or cost per trace grow by more than PCT percent",
    )
    render = sub.add_parser("render", help="write a self-contained HTML report")
    render.add_argument("file", type=Path)
    render.add_argument("-o", "--output", type=Path, required=True)
    render.add_argument("--title", default="")
    args = parser.parse_args(argv)

    try:
        prices = dict(parse_price(p) for p in args.price)
        summaries = summarise(read_steps(args.file), prices)
        baseline = summarise(read_steps(args.before), prices) if args.command == "diff" else []
    except (TraceError, OSError) as exc:
        print(f"atv: {exc}", file=sys.stderr)
        return 2

    if not summaries:
        print(f"atv: {args.file} has no steps", file=sys.stderr)
        return 1
    if args.command == "diff" and not baseline:
        # An empty baseline (an export that failed) would otherwise pass every gate.
        print(f"atv: {args.before} has no steps", file=sys.stderr)
        return 1
    if args.command == "summary":
        print(table(summaries))
        return 0
    if args.command == "diff":
        return _diff(baseline, summaries, args.max_increase, prices)
    steps = [s for summary in summaries for s in summary.steps]
    if args.command == "stats":
        print(stats_table(step_stats(steps)))
        return 0
    if args.command == "bloat":
        bloated = tool_bloat(steps)
        if not bloated:
            print(
                f"atv: no tool step in {args.file} has a 'result'. Record what each tool "
                "returned in that field to measure it.",
                file=sys.stderr,
            )
            return 1
        print(bloat_table(bloated))
        return 0
    try:
        args.output.write_text(html(summaries, args.title or args.file.name), encoding="utf-8")
    except OSError as exc:
        print(f"atv: cannot write {args.output}: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {args.output} ({len(summaries)} traces)")
    return 0


def _diff(
    before: list[Summary],
    after: list[Summary],
    max_increase: float | None,
    prices: Mapping[str, Price],
) -> int:
    old, new = RunTotals.of(before), RunTotals.of(after)
    print(diff_totals(old, new))
    print()
    changes = compare_steps(
        [s for summary in before for s in summary.steps],
        [s for summary in after for s in summary.steps],
    )
    print(diff_table(changes, old.traces, new.traces))
    if max_increase is None:
        return 0
    checks: list[tuple[str, float | Decimal, float | Decimal, str, str]] = [
        ("tokens per trace", old.tokens, new.tokens, f"{old.tokens:,.0f}", f"{new.tokens:,.0f}")
    ]
    if old.cost_usd is not None and new.cost_usd is not None:
        checks.append(
            (
                "cost per trace",
                old.cost_usd,
                new.cost_usd,
                f"${old.cost_usd:.4f}",
                f"${new.cost_usd:.4f}",
            )
        )
    grew = False
    for label, before_value, after_value, before_text, after_text in checks:
        change = growth(before_value, after_value)
        if change is None and after_value > 0:
            # Growth from zero has no percentage, but it exceeds any limit.
            print(
                f"atv: {label} grew from {before_text} to {after_text}, over {max_increase:g}%",
                file=sys.stderr,
            )
            grew = True
        elif change is not None and 100 * change > max_increase:
            print(f"atv: {label} grew {100 * change:.0f}%, over {max_increase:g}%", file=sys.stderr)
            grew = True
    # With prices given, a run whose cost cannot be computed would pass the cost gate unchecked:
    # switching to a model nobody priced is exactly the change the gate is there to catch.
    missing = (
        unpriced_models([s for summary in before + after for s in summary.steps], prices)
        if prices
        else []
    )
    if missing:
        print(
            "atv: cost per trace cannot be compared: no --price for " + ", ".join(missing),
            file=sys.stderr,
        )
    return 1 if grew or missing else 0


if __name__ == "__main__":
    sys.exit(main())
