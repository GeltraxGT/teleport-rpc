# Teleport RPC — binding build contract

Idea: code moves to the data, not data to code. Client ships a small
sandboxed function to the server; it executes next to the dataset; only the
result returns.

## Slices
- A (core): `teleport/sandbox.py` AST-whitelisted interpreter + resource
  limits, `teleport/protocol.py` framed messages, `teleport/server.py`,
  `teleport/client.py`, `teleport/dataset.py`. Tests incl. sandbox escapes.
- B (spec+bench): `SPEC.md` RFC-style, `bench/bench.py` bytes+latency vs
  fetch-raw-then-compute, `bench/results.json` from a real run.
- C (web+cli): `web/` demo visualising function travelling to data,
  `teleport/cli.py`, `bin/teleport`, web contract tests.

## Protocol (binding)
- Transport: TCP, length-prefixed frames: 4-byte BE length + UTF-8 JSON.
- Messages: HELLO/HELLO_ACK (dataset metadata), TELEPORT {id, source,
  args, limits}, RESULT {id, value, stats}, ERROR {id, code, message},
  STATS. JSON values only across the wire.
- Function source: a single Python function definition `def f(rows, ...)`
  in the restricted subset below. Args are JSON values bound by name after
  `rows`.

## Sandbox subset (binding)
Allowed: literals, names, arithmetic/comparison/boolean ops, if/elif/else,
for/while, return, list/dict/set/tuple displays, comprehensions, subscript,
slicing, calls to whitelisted builtins (len, sum, min, max, sorted, abs,
round, int, float, str, bool, list, dict, set, tuple, range, enumerate,
zip) and whitelisted methods (dict get/keys/values/items, str
lower/upper/strip/split/startswith/endswith, list append).
Forbidden: imports, attribute access except whitelisted methods, dunders,
classes, lambdas capturing outside state is allowed only as local values,
global/nonlocal, try/except, with, yield, await, starred tricks that reach
objects, any name not defined locally or whitelisted.
Limits: step budget (default 2,000,000 AST steps), wall-clock deadline
(default 2s), result size cap (default 1 MiB JSON), source size cap 64 KiB,
recursion via nested function definitions allowed but depth-capped.
Interpreter must be a tree-walking evaluator over `ast` — never eval/exec
of client source. Escape attempts raise SandboxError with a code.

## Dataset
Deterministic synthetic sales dataset generated server-side (seeded):
rows of {id, region, product, units, price_cents, ts}. Sizes selectable
1k/10k/100k. Server holds it; client never receives it in teleport mode.

## Benchmark (binding)
Workloads: filter+count, group-by sum, top-k, percentile-ish aggregate.
Compare teleport (source+args up, result down) vs fetch-raw (whole dataset
down, compute client-side with same function run locally in sandbox).
Report bytes each direction + median latency, localhost, methodology
stated. Honest caveats required.

## Rules
GeltraxGT only. PRs merged only after green CI (3.10+3.12). Honest limits:
toy sandbox, not production isolation. No credentials in repo.
