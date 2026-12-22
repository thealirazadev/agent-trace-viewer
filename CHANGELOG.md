# Changelog

## Unreleased

- `atv diff`: compares two runs per trace and can fail CI when tokens or cost grow.
- OpenTelemetry exports: tool results and embedding calls are read too.
- Cached input: steps take `cached_input_tokens` (read from
  `gen_ai.usage.cache_read.input_tokens` in OTel exports), and `--price MODEL=IN,OUT,CACHED`
  prices it at the cached rate.
- `atv diff --max-increase` with `--price` fails when either run uses a model that has no price,
  naming it, instead of passing the cost check because the cost could not be computed.
- Trace files that start with a UTF-8 byte order mark (Windows PowerShell 5.1 writes one) are
  read, and a file that is not UTF-8 fails with its name instead of a traceback.
- A malformed OpenTelemetry export (`resourceSpans` that is not a list, an attribute that is not an
  object, an `intValue` that is not a number, a `status` that is not an object, an attribute
  `key` that is not a string) fails with `file: reason` instead of a traceback.
- `atv diff` exits 1 when the baseline has no steps, and `--max-increase` fails when tokens or
  cost per trace grow from zero, which has no percentage and used to pass.
- Terminal tables show control characters in trace ids and step names as escapes (`\x1b`, `\n`),
  so a made-up tool name cannot send terminal escape sequences or break the columns.
- JSONL and collector files are split on newlines only, so a tool result holding an unescaped
  U+2028, U+2029 or NEL (valid inside a JSON string) no longer fails as invalid JSON.
- A JSONL trace whose first step carries an OTLP payload is read as JSONL; a file counts as an
  OpenTelemetry export only when its first JSON value has a top-level `resourceSpans`.
- A line nested too deeply to decode fails with `file:line: reason` instead of a traceback.
- `--max-increase` refuses `nan` and infinities, which let every run pass the gate.
- Half of a surrogate pair (a JSON `\ud83d` escape whose partner was cut off) is read as U+FFFD,
  so `bloat` and `render` no longer crash on a tool result truncated mid-emoji.
- Characters the console cannot encode (CJK or emoji in a Windows CI log) print as escapes
  instead of crashing the table, and a boolean OTel token count is read as no tokens, not 1.

## 0.3.0 - 2026-11-30

- `atv bloat`: how much of each tool's returned text is repetition, ranked by the bytes a
  trimmer could recover. Packs each result on its own with raw deflate, so the number describes
  what a trimmer sees rather than what a cache would.
- Steps take an optional `result` field: what the step handed back. Text is kept byte for byte,
  JSON is stored compactly with sorted keys.

## 0.2.0 - 2026-11-09

- Reads OpenTelemetry OTLP/JSON exports that follow the GenAI semantic conventions (model calls
  and tool executions; hex or base64 trace ids; array attributes). Verified against the
  OpenTelemetry Python SDK's encoder; an example export is in `examples/`.
- `atv stats`: calls, errors, p50/p95/max latency, and tokens per model and tool, slowest first.
- CI on Linux, macOS, and Windows with Python 3.11 and 3.13; coverage gate at 95 percent.

## 0.1.0

JSONL trace format, `atv summary`, and the self-contained HTML report.
