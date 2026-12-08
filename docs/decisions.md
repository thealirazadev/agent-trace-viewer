# Design decisions

## 1. One JSONL line per step

A trace is the list of steps one agent run took. Each line is one step:

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `trace_id` | string | yes | Groups steps into one run (a conversation turn, an eval case) |
| `kind` | `model` or `tool` | yes | A model call or a tool call |
| `name` | string | yes | Model id or tool name |
| `latency_ms` | integer >= 0 | yes | Wall time of the step |
| `turn` | integer | no | Turn number inside the trace, default 0 |
| `input_tokens`, `output_tokens` | integer >= 0 | no | Provider-reported usage, default 0 |
| `cached_input_tokens` | integer, at most `input_tokens` | no | Input read from the provider's prompt cache, default 0 |
| `error` | string | no | Set when the step failed |
| `detail` | object | no | Anything else (tool input, stop reason); shown as JSON |
| `result` | string or JSON | no | What the step returned; measured by `atv bloat` |

JSONL streams, appends, and greps well, and every agent framework can write it. Shopwright's
`traces` table has these columns already, so its export is one SQL query (see README); that query
swaps in the model id for model steps, which Shopwright names by stop reason.

## 2. Static HTML, no server

`atv render` writes one self-contained HTML file: inline CSS, no JavaScript, no network. It can
be attached to a pull request, uploaded as a CI artifact, or opened from disk. A live viewer
would need a server and a build step for the same information.

## 3. Strict parsing with line numbers

A malformed line fails the run with `file:line: reason`, rather than being skipped. A trace
viewer that silently drops steps would hide exactly the failures it exists to show.

## 4. Cost is opt-in

Prices change and differ by model, so the tool never hardcodes them. Pass
`--price MODEL=IN,OUT` (USD per million tokens) to add cost columns; without it, the report shows
tokens only. Cache reads are a subset of input, as in OpenTelemetry's
`gen_ai.usage.cache_read.input_tokens`, and an agent with a warm cache pays a fraction of the input
rate for them, so an optional third rate prices them; leaving it out charges them in full, which can
only overstate cost. Cache writes are charged at the input rate.

## 5. Repetition is measured, not guessed

`atv bloat` packs each tool result with deflate and reports the ratio. Compressibility is the
one property of a payload that can be measured exactly and cheaply, with no model, no token
estimate, and no threshold anyone has to agree on.

Two choices inside it:

- **Each result is packed on its own.** A trimmer sees one tool result at a time, so that is
  what the number has to describe. Packing a tool's results together would also count the
  repetition *between* calls, which only a cache can recover, and would flatter every tool
  that is called more than once.
- **Raw deflate, no container.** The zlib and gzip headers are a fixed cost that would show up
  as false repetition on small results. Without them a unique payload packs to roughly its own
  size, so `repetition` falls to zero instead of going negative.

The ratio does not say that trimming is safe. Test logs and a source file can pack to the same
ratio while only one of them survives being cut, because compression counts repeated bytes and
an agent needs particular ones. The command ranks candidates; an eval decides.

## 6. No dependencies

The standard library covers JSON, HTML escaping, and argument parsing. Nothing to audit or
upgrade.

- **OpenTelemetry as the second input format.** It is the vendor-neutral way agent frameworks
  export traces, and the GenAI conventions name exactly the fields `atv` needs. Only GenAI spans
  become steps, so a full application trace stays readable. The format is detected from the
  file, so there is no flag to forget.
- **Nearest-rank percentiles.** With a handful of calls, interpolated percentiles invent
  latencies that never happened; nearest-rank always reports a real one.

## 7. Diffs compare per-trace averages and gate on spend only

`atv diff` divides calls, tokens, and cost by the number of traces in each run, because a
before and after run rarely cover the same number of cases. Latency percentiles are shown for
every step but never fail the command: wall time moves with provider load, and a gate that
flakes gets switched off. Tokens and cost per trace are deterministic enough for a model and a
prompt to be gated in CI with `--max-increase`. When prices are given, a run with an unpriced
model fails the gate: its cost is unknown, and a model switch is the change most likely to move
spend. Growth from zero has no percentage, so it counts as over any limit, and an empty
baseline fails the command: a gate that passes when the baseline export broke checks nothing.
