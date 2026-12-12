# Teleport RPC Protocol Specification

```
Teleport RPC                                            Version 0.1
Category: Experimental                                  Slice B (spec + bench)
Status: Draft for implementation against CONTRACT.md
```

## Abstract

Teleport RPC inverts the usual data-access pattern: instead of moving data
to the code, the client ships a small function to the server, the server
executes it next to the dataset in a restricted interpreter, and only the
result travels back. A filter over 100,000 rows that would download
megabytes of JSON becomes a few hundred bytes of source going up and a
few bytes of answer coming down.

This document specifies the wire protocol, the sandboxed function subset,
resource limits, and error semantics. It also states plainly what the
sandbox is **not**: it is a toy, same-process AST interpreter built to
demonstrate code mobility and measure the byte/latency trade-off. It is
not production isolation, and Section 10 attacks it accordingly.

## Status of This Memo

This is an experimental specification for a demonstration system. The
binding source of truth for scope is `CONTRACT.md` in this repository.
Where the contract is silent, this document makes a decision and marks it
**PROPOSED**; the coordinator reconciles those points against the core
implementation (Slice A) at integration. Section 14 lists every such
point in one place.

## Conformance Language

The key words **MUST**, **MUST NOT**, **SHOULD**, **SHOULD NOT**, and
**MAY** are to be interpreted as described in RFC 2119 / RFC 8174.

## Table of Contents

1. Introduction
2. Terminology
3. Architecture
4. Dataset Model
5. Wire Format
6. Function Source and Argument Binding
7. Sandbox Subset
8. Resource Limits
9. Error Handling
10. Security Considerations
11. Comparison with Alternatives
12. Benchmark Methodology
13. Versioning and Compatibility
14. Open Issues / Integration Reconciliation
15. IANA Considerations
16. References
Appendix A. Example Session
Appendix B. Implementer Checklist

---

## 1. Introduction

### 1.1 Problem

Analytical questions over a server-held dataset ("how many orders in the
north region had at least 5 units?", "revenue by region", "top 10 rows")
have answers that are tiny compared to the dataset. The conventional
client pattern — download the rows, compute locally — pays transfer and
parse cost proportional to the dataset for every question. A query API
(SQL, GraphQL, a bespoke endpoint per question) fixes the bytes but
requires the question to be anticipated and expressed in the server's
query language.

Teleport RPC explores the third option: the question itself is code, sent
to the data. The client writes a small pure function over `rows`; the
server runs it in a restricted subset of Python with hard resource
limits; the JSON result returns.

### 1.2 Non-Goals

- **Not a database.** One in-memory, read-only, synthetic dataset. No
  persistence, no writes, no transactions, no indexing, no query planner.
- **Not production isolation.** See Section 10. Anyone who can reach the
  port can run subset code on the server host's CPU. There is no
  authentication or TLS in version 0.1.
- **Not a general RPC framework.** One operation (teleport a function),
  plus handshake, stats, and a benchmark-only raw fetch.
- **Not confidentiality.** A function that can read every row can return
  the dataset a megabyte at a time (Section 10.2). Teleport controls
  *where computation happens*, not *who may see the data*.

## 2. Terminology

- **Dataset** — the server-held list of row objects (Section 4).
- **Rows** — the dataset as seen by a teleported function: a list of
  dicts bound to the function's first parameter.
- **Teleport** — one request/response exchange carrying function source
  and arguments up, and a result or error down.
- **Subset** — the restricted Python dialect defined in Section 7.
- **Sandbox** — the tree-walking interpreter that evaluates subset code.
  It never uses `eval`/`exec` on client source.
- **Step** — one unit of interpreter work charged against the step
  budget (Section 8.2).
- **Fetch-raw** — the benchmark baseline: download the whole dataset and
  compute client-side (Section 5.6).

## 3. Architecture

```
  client                                   server
  ------                                   ------
  Client(host, port)                       serve(port, dataset_size)
    |  HELLO  -------------------------->    |
    |  <-----------------------  HELLO_ACK   |  dataset metadata + limits
    |  TELEPORT {source, args, limits} ->    |
    |                                        |  parse source (ast)
    |                                        |  validate against subset
    |                                        |  interpret next to dataset
    |  <-----------------------  RESULT      |  {value, stats}
    |     or ERROR {code, message}           |
```

Roles:

- The **server** owns the dataset, generated deterministically at startup
  from a seed. It accepts TCP connections, speaks the framed protocol of
  Section 5, and executes teleported functions in the sandbox.
- The **client** is a thin library: connect, handshake, send source and
  JSON arguments, receive a JSON value and execution statistics.
- The **sandbox** is a pure function
  `run_function(source, rows, args) -> value` with no I/O. The same
  sandbox runs client-side in the fetch-raw benchmark baseline, so both
  modes execute identical semantics.

Assumed programming interface (contract; reconciled at integration):

```python
teleport.client.Client(host, port)
    .hello()                  -> dict
    .teleport(source, args)   -> (value, stats)   # stats: bytes_in/bytes_out/...
    .fetch_raw()              -> rows
teleport.server.serve(port, dataset_size)         # context/thread helper
teleport.sandbox.run_function(source, rows, args) -> value
```

## 4. Dataset Model

The dataset is synthetic sales data, generated server-side from a fixed
seed so runs are reproducible. Sizes are selectable: 1,000 / 10,000 /
100,000 rows. Each row is a JSON object:

| Field         | Type    | Meaning                                  |
|---------------|---------|------------------------------------------|
| `id`          | integer | Row identifier, unique within dataset    |
| `region`      | string  | Sales region                             |
| `product`     | string  | Product name                             |
| `units`       | integer | Units sold                               |
| `price_cents` | integer | Unit price in cents (no float money)     |
| `ts`          | integer | Timestamp, epoch seconds                 |

The client never receives the dataset in teleport mode. `HELLO_ACK`
advertises the schema (field names and types) and dataset size so a
client can write a function without guessing field names; it does not
advertise row values. (Advertising distinct `region` values is
**PROPOSED** as a convenience; it leaks a small amount of metadata and
should be a server option, default off — see Section 10.6.)

The dataset is immutable for the life of the server. A teleported
function MUST NOT be able to mutate it, directly or through aliasing:
the interpreter passes rows by value (deep copy) or through an immutable
view, so `rows.append(...)`, `rows[0]["units"] = 0`, and friends affect
only the function's private copy. Whether the copy is eager or
copy-on-write is an implementation choice; the observable semantics are
"mutations are local and discarded".

## 5. Wire Format

### 5.1 Framing

Transport is TCP. Each message is one frame:

```
+---------------------------+-----------------------------+
| length: uint32 big-endian | payload: UTF-8 JSON object  |
| (payload byte count)      | (exactly `length` bytes)    |
+---------------------------+-----------------------------+
```

- The payload MUST be a single JSON object (RFC 8259), UTF-8 encoded.
- JSON values only cross the wire: no pickle, no Python repr, no binary.
- `NaN`, `Infinity`, and `-Infinity` are not valid JSON and MUST be
  rejected on receipt and never emitted.
- Receivers MUST enforce a maximum frame size *before* allocating the
  payload buffer (Section 8.1), and MUST handle partial reads and
  multiple frames arriving in one TCP segment.
- A frame whose payload is not a JSON object is a protocol error
  (`BAD_FRAME` / `BAD_JSON`, Section 9); the server SHOULD close the
  connection after sending the error, since stream resynchronisation is
  impossible once framing is lost.

### 5.2 Message Envelope

Every message is a JSON object with a `type` field. Requests that expect
a response carry a client-chosen `id` (integer or string, unique among
in-flight requests on the connection); the response echoes it. Unknown
fields MUST be ignored (forward compatibility). An unknown `type` MUST
be answered with `ERROR` code `UNKNOWN_TYPE`.

| Type         | Direction       | Purpose                              |
|--------------|-----------------|--------------------------------------|
| `HELLO`      | client → server | Handshake                            |
| `HELLO_ACK`  | server → client | Dataset metadata, limits, version    |
| `TELEPORT`   | client → server | Ship a function                      |
| `RESULT`     | server → client | Function result + stats              |
| `ERROR`      | server → client | Any failure, with a code             |
| `STATS`      | both            | Server counters (request/response)   |
| `FETCH_RAW`  | client → server | Benchmark only: download dataset     |
| `RAW_RESULT` | server → client | Benchmark only: the rows             |

`FETCH_RAW`/`RAW_RESULT` are **PROPOSED** names for the benchmark
extension (Section 5.6); the other names are binding per the contract.

### 5.3 HELLO / HELLO_ACK

The client SHOULD send `HELLO` first; the server MUST accept `TELEPORT`
without a prior `HELLO` (the handshake is informational, not a gate —
there is no authentication to gate on).

```json
{"type": "HELLO", "id": 0, "protocol_version": "0.1"}
```

```json
{
  "type": "HELLO_ACK",
  "id": 0,
  "protocol_version": "0.1",
  "server_version": "0.1.0",
  "dataset": {
    "size": 100000,
    "schema": [
      {"name": "id", "type": "integer"},
      {"name": "region", "type": "string"},
      {"name": "product", "type": "string"},
      {"name": "units", "type": "integer"},
      {"name": "price_cents", "type": "integer"},
      {"name": "ts", "type": "integer"}
    ]
  },
  "limits": {
    "max_source_bytes": 65536,
    "max_steps": 2000000,
    "deadline_ms": 2000,
    "max_result_bytes": 1048576
  }
}
```

### 5.4 TELEPORT

```json
{
  "type": "TELEPORT",
  "id": 1,
  "source": "def f(rows, region):\n    ...\n",
  "args": {"region": "north"},
  "limits": {"max_steps": 500000, "deadline_ms": 500}
}
```

- `source` (string, required): one function definition in the subset
  (Sections 6–7). Capped at 64 KiB (Section 8).
- `args` (object, default `{}`): JSON values bound by name to the
  parameters after `rows`.
- `limits` (object, optional): per-request limit *reductions*. A client
  MAY ask for stricter limits than the server defaults; the server MUST
  clamp every value to its own policy maximum and MUST NOT honour a
  request to raise a limit above server policy. Unknown limit keys MUST
  be ignored. **PROPOSED** keys: `max_steps`, `deadline_ms`,
  `max_result_bytes`.

### 5.5 RESULT

```json
{
  "type": "RESULT",
  "id": 1,
  "value": {"north": 123456, "south": 98765},
  "stats": {
    "bytes_in": 312,
    "bytes_out": 96,
    "steps": 812340,
    "duration_ms": 41.2,
    "dataset_size": 100000,
    "result_bytes": 31
  }
}
```

- `value`: the function's return value as JSON (conversion rules in
  Section 7.6). A function that returns nothing yields `null`.
- `stats.bytes_in`: frame bytes received by the server for this request
  (client → server, including the 4-byte length prefix). **PROPOSED**
  semantics; the benchmark depends on this direction convention.
- `stats.bytes_out`: frame bytes sent by the server for this response
  (server → client, including prefix). Because `bytes_out` is inside the
  frame it measures, implementations compute it by fixpoint (serialise,
  measure, re-serialise with the measured value until stable) or report
  the payload size excluding the stats object; either is acceptable if
  documented. The benchmark treats it as wire bytes.
- `stats.steps`: interpreter steps charged (Section 8.2).
- `stats.duration_ms`: server-side execution wall time.
- `stats.result_bytes`: serialised size of `value` alone.

### 5.6 STATS

**PROPOSED** shape (contract names the message, not its fields): the
client sends `{"type": "STATS", "id": n}`; the server replies with the
same type and id plus a `stats` object of cumulative counters —
connections accepted, teleports executed, errors by code, total steps,
total bytes in/out, uptime. Counters are per-process and reset on
restart. STATS MUST NOT expose dataset contents or other clients'
sources.

### 5.7 FETCH_RAW / RAW_RESULT (benchmark extension)

```json
{"type": "FETCH_RAW", "id": 2}
{"type": "RAW_RESULT", "id": 2, "rows": [ {...}, {...} ]}
```

This exists for exactly one reason: the benchmark baseline
("fetch the dataset, compute client-side") needs the dataset. It defeats
the entire purpose of the protocol and MUST be disableable; a server
exposed to anyone untrusted MUST run with it disabled, and it SHOULD be
disabled by default outside benchmark runs. At 100k rows the response is
on the order of 10 MB of JSON in a single frame, which is why the frame
cap is asymmetric (Section 8.1). A production design would paginate or
stream; this one deliberately does not, because the naive whole-dataset
download *is* the baseline being measured.

### 5.8 Connection Lifecycle

- One connection carries any number of sequential request/response
  exchanges. Requests on one connection are processed in order;
  pipelining (sending request *n+1* before response *n*) is **PROPOSED**
  as not supported in 0.1 — clients wait for each response, matching by
  `id` anyway.
- The server SHOULD handle connections concurrently (thread or process
  per connection) but MUST bound total concurrency; unbounded thread
  spawn per connection is a trivial DoS (Section 10.5).
- Either side may close at any time. A client that disconnects
  mid-execution does not cancel work already running in 0.1; the
  deadline limit bounds the waste.
- No keepalive, no TLS, no compression in 0.1. All three are obvious
  future work; compression in particular would change benchmark numbers
  (Section 12).


## 6. Function Source and Argument Binding

- `source` MUST be exactly one top-level function definition,
  conventionally named `f`, whose first parameter is `rows`:

  ```python
  def f(rows, region, min_units):
      count = 0
      for r in rows:
          if r["region"] == region:
              if r["units"] >= min_units:
                  count = count + 1
      return count
  ```

- Parameters after `rows` are bound by name from `args`. A missing
  argument, or an `args` key with no matching parameter, is `BAD_ARGS`.
  Parameter defaults, `*args`, `**kwargs`, and keyword-only parameters
  are **PROPOSED** as outside the subset (every parameter is supplied
  explicitly; the wire is the signature).
- Decorators are forbidden. Annotations, if present, are ignored
  (**PROPOSED**) or rejected; they carry no meaning here.
- Nested function definitions inside the body are allowed (helpers,
  recursion), depth-capped (Section 8). Lambdas are allowed only as
  local values — stored in a local or passed to a whitelisted builtin
  such as `sorted(..., key=...)`; a lambda MUST NOT appear in the
  result (it is not JSON, Section 7.6).
- The function is pure by construction: no I/O, no imports, no clock, no
  randomness. Same rows + same args ⇒ same result. The server MAY cache
  by (source hash, args, dataset version); 0.1 does not.

## 7. Sandbox Subset

The interpreter is a tree-walking evaluator over Python's `ast`. Client
source is parsed, validated node-by-node against this section, and
interpreted. It is **never** passed to `eval`, `exec`, or `compile` for
execution. Any construct outside the subset raises `SandboxError` with a
code (Section 9) before or during execution; validation SHOULD reject
statically where possible so a forbidden construct fails fast rather
than after partial work.

### 7.1 Grammar (informal EBNF)

```
source      := funcdef
funcdef     := "def" NAME "(" "rows" ("," NAME)* ")" ":" suite
suite       := statement+
statement   := assign | augassign | return | if | for | while
             | funcdef | expr_stmt | "break" | "continue" | "pass"
assign      := target "=" expr
augassign   := target ("+=" | "-=" | "*=" | ...) expr   ; PROPOSED
target      := NAME | subscript | "(" target ("," target)* ")"
if          := "if" expr ":" suite ("elif" expr ":" suite)*
               ("else" ":" suite)?
for         := "for" target "in" expr ":" suite
while       := "while" expr ":" suite
return      := "return" expr?
expr        := literal | NAME | binop | unaryop | boolop | compare
             | call | subscript | slice | display | comprehension
             | lambda
display     := "[" exprs? "]" | "(" exprs? ")" | "{" exprs? "}"
             | "{" (expr ":" expr) ("," expr ":" expr)* "}"
comprehension := "[" expr "for" target "in" expr ("if" expr)* "]"
             |  "{" ... "}" | "(" ... ")"   ; list/set/dict/genexp
call        := (NAME | expr "." METHOD) "(" args? ")"
```

Assignment, augmented assignment, and tuple unpacking targets are
**PROPOSED** clarifications (the contract lists expression and control
constructs; assignment is obviously implied). The benchmark workloads
deliberately use none of the proposed-only constructs, so they run under
the strictest reading of the contract.

### 7.2 Allowed Constructs

- Literals: integers, floats, strings, `True`, `False`, `None`.
- Names defined locally (parameters, assignments, loop variables,
  nested functions) and the whitelisted builtins below. Any other name
  is rejected — there is no ambient namespace to leak.
- Arithmetic (`+ - * / // % **`), comparison (`== != < <= > >= in
  not in`, identity only against `None`/`True`/`False` — **PROPOSED**),
  boolean (`and or not`), unary (`- + not ~`).
- `if`/`elif`/`else`, `for`, `while`, `break`, `continue`, `return`.
- List/dict/set/tuple displays; list/set/dict comprehensions and
  generator expressions (consumed by whitelisted builtins).
- Subscript and slicing, including negative indices and slice steps.
- Calls to whitelisted builtins and whitelisted methods (7.3, 7.4),
  and to locally defined functions.
- String concatenation/repetition, list concatenation/repetition —
  subject to the size charges of Section 8.2, because ` "x" * 10**9`
  is one AST node and a gigabyte.

### 7.3 Whitelisted Builtins

`len, sum, min, max, sorted, abs, round, int, float, str, bool, list,
dict, set, tuple, range, enumerate, zip`

Semantics follow Python, with these constraints:

- `sorted` MAY take `key=` (a local lambda/function) and `reverse=`.
  No other builtin takes keyword arguments except where Python requires
  them (**PROPOSED**).
- `range` length, `list(...)`/`tuple(...)` materialisation, and
  `sum`/`min`/`max`/`sorted` over an iterable are charged steps
  proportional to the number of elements (Section 8.2); a builtin must
  not be a way to do unbounded work for one step.
- `int(x)` / `float(x)` / `str(x)` conversions are size-capped
  (**PROPOSED**: reject digit strings longer than, say, 4,300 digits —
  CPython's own int↔str limit exists because this is a real DoS vector).
- `dict(...)` from pairs, `set(...)`, `zip`, `enumerate` behave as in
  Python. `zip`/`enumerate` results must be materialised by a
  comprehension or `list(...)` to cross into the result.

### 7.4 Whitelisted Methods

| Receiver | Methods                                            |
|----------|----------------------------------------------------|
| dict     | `get`, `keys`, `values`, `items`                   |
| str      | `lower`, `upper`, `strip`, `split`, `startswith`, `endswith` |
| list     | `append`                                           |

- Attribute access is allowed **only** as the callee of a call to one of
  these methods. `x.get` as a value, `x.__class__`, `x.real`, and every
  other attribute are rejected statically. Dunder names are forbidden
  everywhere, in any position.
- The receiver type is checked at runtime: `"s".get(...)` or
  `{}.append(...)` is a sandbox type error, not a Python `AttributeError`
  leaking host objects. Methods are dispatched by the interpreter to
  known-safe implementations, never by `getattr` on the host object.
- `str.split` with no argument splits on whitespace (Python semantics).
  `dict.get` takes an optional default. `list.append` returns `None`.

### 7.5 Forbidden Constructs

Non-exhaustive; anything not in 7.2 is forbidden:

- Imports of any kind; `__import__` does not exist in the namespace.
- Classes, metaclasses, descriptors; attribute access beyond 7.4.
- `global`, `nonlocal`; closures over anything but locals.
- `try`/`except`/`finally`, `with`, `yield`, `await`, `async`.
  (No exception handling in subset code: a runtime fault — division by
  zero, bad subscript, type error — aborts the teleport with an `ERROR`.
  This is deliberate: it keeps the interpreter small and prevents
  error-message oracle games inside the function, at the cost of
  ergonomics.)
- Walrus `:=`, ternary `a if c else b`, f-strings, starred expressions
  and `**` unpacking, `del`, `assert`, `raise`. (Ternary and walrus are
  **PROPOSED** exclusions — the contract does not list them; adding them
  later is a compatible extension.)
- Any name not defined locally or whitelisted, including all other
  builtins (`open`, `print`, `eval`, `getattr`, `vars`, ...). There is
  no `print`: the function's only output channel is its return value.

### 7.6 Result Conversion

The return value MUST be JSON-representable:

- `None`, bool, int, float (finite only), str → as-is.
- list → array; tuple → array (**PROPOSED**); dict → object, keys MUST
  be strings (non-string keys are `RESULT_NOT_JSON`, not silently
  stringified).
- set, lambda, function, range, zip/enumerate objects, and any nested
  occurrence thereof → `RESULT_NOT_JSON`.
- The serialised result MUST fit the result size cap (default 1 MiB),
  checked on the encoded bytes: `RESULT_TOO_LARGE`.
- Integers are arbitrary precision in Python; a result integer with an
  absurd number of digits is bounded by the result cap on the wire, but
  producing it is bounded by Section 8.2 charges, not by the cap.

### 7.7 Semantics Notes

- Truthiness, equality, ordering, and numeric promotion follow Python.
  `1 == True` is `True`; `"1" == 1` is `False`; comparing incompatible
  types with `<` is a runtime error. Dict equality is by content.
- Iteration order of dicts is insertion order; of sets, unspecified —
  functions that need determinism MUST `sorted(...)` before returning.
  (The server SHOULD also make set iteration deterministic per run or
  document that it is not; **PROPOSED**.)
- Recursion through nested functions is allowed; call depth is capped
  (Section 8) and exceeding it is `RECURSION_LIMIT`, not a host crash.
- The interpreter MUST NOT leak host exceptions as-is: every fault
  becomes a `SandboxError` with a code and a message that contains no
  host paths, object reprs, or memory addresses.

## 8. Resource Limits

### 8.1 Limit Table

| Limit                | Default     | Enforced where                     |
|----------------------|-------------|------------------------------------|
| Source size          | 64 KiB      | Before parse (`SOURCE_TOO_LARGE`)  |
| Args size            | 256 KiB **PROPOSED** | Before binding (`BAD_ARGS`) |
| Inbound frame        | 1 MiB **PROPOSED**   | Before allocation (`BAD_FRAME`) |
| Outbound RESULT frame| result cap + envelope | Before send (`RESULT_TOO_LARGE`) |
| RAW_RESULT frame     | dataset-sized (benchmark only) | —            |
| Step budget          | 2,000,000   | During interpretation (`STEP_BUDGET`) |
| Wall-clock deadline  | 2 s         | During interpretation (`DEADLINE`) |
| Result size          | 1 MiB JSON  | After conversion (`RESULT_TOO_LARGE`) |
| Call depth           | 64 **PROPOSED** | During interpretation (`RECURSION_LIMIT`) |
| JSON nesting depth   | 100 **PROPOSED** | During parse (`BAD_JSON`)     |

Defaults for source size, steps, deadline, and result size are binding
per the contract. A client MAY request stricter per-request limits
(Section 5.4); the server clamps to policy.

### 8.2 Step Counting

One step is charged per AST node evaluated (**PROPOSED** definition; the
contract fixes the budget, not the accounting). That alone is not
enough, because single nodes can do unbounded host work. The
interpreter MUST additionally charge proportionally for:

- builtin calls over iterables (`sum`, `sorted`, `min`, `max`, `list`,
  `set`, `tuple`, `dict`, `zip`, `enumerate` materialisation):
  O(n) or O(n log n) steps for n elements;
- `range(n)` materialisation and iteration;
- string/list repetition and concatenation: steps proportional to the
  resulting size;
- integer arithmetic on large integers: steps proportional to operand
  size, and `**` MUST be rejected or charged by result magnitude
  (`9**9**9` is three nodes and ~370M digits — the canonical example);
- `str(x)` / `int(x)` conversions: proportional to digit count;
- slicing and comprehension iteration: proportional to elements touched.

If the implementation charges only per-node (a legitimate 0.1
simplification), the deadline is the only backstop against single-op
bombs, and Section 10.3's caveats apply in full. Either way, the budget
MUST be checked during execution, not merely estimated beforehand.

Sizing note: a lean loop body over 100,000 rows costs on the order of
10–15 nodes per row, i.e. 1.0–1.5M steps — inside the 2M default, but
not by a wide margin. Workload authors should keep loop bodies
node-lean; server operators benchmarking heavier functions may raise
the server policy maximum (never via client request).

### 8.3 Deadline Enforcement

The interpreter checks a monotonic clock at least every N steps
(**PROPOSED** N = 1,024) and aborts with `DEADLINE` when exceeded.
Checks between bytecodes cannot preempt a single long host operation
(a huge `sorted`, a giant multiplication); proportional step charges
(8.2) exist to keep any single operation small. The deadline is a
latency bound, not a hard real-time guarantee.

### 8.4 Memory

Version 0.1 has **no hard memory cap** — stated plainly because it is
the sandbox's weakest point. A function can allocate lists/strings
bounded only by step charges (if proportional) and the deadline. The
result cap bounds what leaves, not what is allocated. A production
version needs a process boundary with an OS memory limit (Section 10.7);
an in-process interpreter cannot reliably account its own allocations.


## 9. Error Handling

Every failure is an `ERROR` frame; the connection stays usable after an
application-level error (only framing loss, Section 5.1, closes it).

```json
{"type": "ERROR", "id": 1, "code": "STEP_BUDGET",
 "message": "step budget exceeded (2000000)"}
```

| Code                | Meaning                                             |
|---------------------|-----------------------------------------------------|
| `BAD_FRAME`         | Frame too large / malformed length prefix           |
| `BAD_JSON`          | Payload not a JSON object, non-finite numbers, nesting too deep |
| `UNKNOWN_TYPE`      | Unrecognised message `type`                         |
| `SOURCE_TOO_LARGE`  | Source exceeds 64 KiB                               |
| `BAD_SOURCE`        | Source does not parse, or is not one `def f(rows, ...)` |
| `SANDBOX_REJECTED`  | Construct outside the subset (static validation)    |
| `BAD_ARGS`          | Missing/extra argument, args not an object/too large |
| `STEP_BUDGET`       | Step budget exhausted                               |
| `DEADLINE`          | Wall-clock deadline exceeded                        |
| `RECURSION_LIMIT`   | Call depth cap exceeded                             |
| `RUNTIME`           | Type error, division by zero, bad subscript/key, etc. |
| `RESULT_NOT_JSON`   | Return value not JSON-representable (7.6)           |
| `RESULT_TOO_LARGE`  | Serialised result exceeds cap                       |
| `FETCH_RAW_DISABLED`| Raw fetch requested but disabled on this server     |
| `INTERNAL`          | Server bug; message MUST NOT leak internals         |

`SandboxError` in the interpreter carries one of these codes; the
server maps it to the `ERROR` frame unchanged. Messages are for humans
debugging their function ("name 'os' is not defined", "attribute
'__class__' is forbidden") and MUST NOT contain host file paths, stack
traces, or object identities. Error *timing* and *codes* are an oracle
(Section 10.6); that is accepted in 0.1 and noted, not solved.

## 10. Security Considerations

This section attacks the design honestly, per the contract's rule:
**toy sandbox, not production isolation.**

### 10.1 Threat Model

The attacker can open TCP connections and send arbitrary frames. There
is no authentication, no TLS, no per-client quota in 0.1. The assets at
risk are: host CPU/memory, the dataset's confidentiality, the host
process itself (and everything it can reach — files, network, other
tenants), and availability for other clients. The sandbox's job is to
make subset code *boring*: no I/O, no imports, no host objects. It is a
correctness and resource-management boundary for a demo, not a security
boundary against a determined attacker.

### 10.2 Confidentiality: There Isn't Any

A teleported function can read every field of every row. The 1 MiB
result cap limits one response, not total exfiltration:
`return rows[0:5000]`, then `rows[5000:10000]`, … reconstructs the
dataset in ~20 calls at 100k rows; encoding tricks (returning sums over
bit-planes, answering yes/no questions) extract it even under much
smaller caps. **Teleport RPC is not access control.** If the dataset is
sensitive, the only safe configurations are: don't expose the port,
authenticate and authorise callers as if they had full read access
(because they do), or restrict functions to vetted, pre-registered
queries — at which point it is a stored-procedure system (Section 11).
`FETCH_RAW`, if enabled, simply skips the pretence.

### 10.3 Resource Exhaustion (CPU / Memory)

The step budget and deadline bound *interpreter* work. The gaps:

- **Single-op bombs.** `9**9**9`, `"x" * 10**9`, `[0] * 10**9`,
  `sum(range(10**12))` (if `range`/`sum` are not charged
  proportionally), giant-int multiplication, `str(10**10**6)`. Each is
  a handful of AST nodes. Mitigation is proportional charging
  (Section 8.2) plus magnitude caps on `**` and repetition; without
  them, the 2-second deadline check — which only runs *between*
  operations — fires after the allocation or multiplication has already
  consumed the machine. A single `sorted` over a huge list built by
  repetition has the same shape.
- **Memory.** No hard cap (Section 8.4). Repeated allocations across
  many concurrent connections multiply the problem; the OS OOM killer
  becomes the de-facto limit, and it does not distinguish attacker from
  server.
- **Comprehension blowup.** `[[x for x in rows] for y in rows]` is
  quadratic work in few nodes; per-element step charging catches it,
  per-node-only counting does not.
- **Fairness.** One client can saturate all cores with deadline-length
  requests back-to-back. No quotas, no priorities, no admission control
  in 0.1.

### 10.4 Sandbox Escape

The interpreter never `eval`s client source and dispatches methods by
whitelist with receiver-type checks, which removes the classic escape
routes (`__class__.__subclasses__()`, `().__class__.__base__`, format-
string attribute access — f-strings and `str.format` are both absent).
What remains:

- **Interpreter bugs are host compromise.** The sandbox runs in the
  server process with the server's privileges. Any bug that lets subset
  code reach a host object — a whitelisted method dispatched via
  `getattr` on an unchecked receiver, a builtin passed through unwrapped
  (`sorted` with a hostile `key` is fine; `dict` constructor tricks are
  the kind of thing to audit), a name-resolution fallback to Python
  globals — is remote code execution as the server user. AST-whitelist
  sandboxes have a long history of exactly these escapes; treat the
  whitelist as *attack surface*, keep it minimal, and fuzz it.
- **Value-level confusion.** Rows contain only JSON values (dict, list,
  str, int, float, bool, None), so no host object enters through the
  dataset — as long as the server really builds rows from JSON-shaped
  data and the copy semantics of Section 4 hold. If a future dataset
  contains richer Python objects, the subset's safety argument collapses.
- **Error and repr leakage.** Exceptions stringified carelessly can leak
  paths or addresses; Section 7.7 forbids it, tests should enforce it.

### 10.5 Protocol-Level Attacks

- **Frame-length DoS:** a 4-byte prefix claiming 4 GiB must be rejected
  before allocation (Section 5.1/8.1), or one connection pins memory.
- **JSON bombs:** deeply nested arrays/objects exhaust parser recursion;
  duplicate keys and huge numbers (a 1 MiB integer literal in args)
  stress conversion. Depth and size caps (Section 8.1) are the fix.
- **Slow-loris:** connections that trickle bytes hold server threads.
  Read timeouts and bounded concurrency are required even in a demo;
  their absence is a known 0.1 gap if unimplemented.
- **No TLS:** source, args, and results are plaintext; a network
  attacker reads and modifies them. No authentication: anyone who can
  reach the port is a fully privileged caller (Section 10.2).

### 10.6 Oracles and Side Channels

Error codes distinguish "rejected statically" from "ran and faulted";
`stats.steps` and `duration_ms` report exactly how much work a function
did; result sizes leak aggregate properties. An attacker can binary-
search dataset properties through crafted predicates even if results
were capped at one bit. This is inherent to letting callers run
arbitrary predicates over data — differential privacy is the (out of
scope) discipline that addresses it. `HELLO_ACK` metadata (schema, size,
and especially distinct region values if advertised) is a small,
deliberate leak; keep it minimal.

### 10.7 What Production Would Require

- Process (or VM/WASM) isolation per execution or per tenant, with OS
  CPU/memory limits (cgroups/rlimits), seccomp, no filesystem, no
  network egress, unprivileged user.
- Authentication, authorisation, TLS, per-client quotas and rate
  limits, audit logging of source hashes.
- A reviewed sandbox (WASM runtime, V8 isolates, Firecracker) instead
  of a hand-rolled interpreter — see Section 11.
- Dataset access policy designed on the assumption that callers can
  extract everything their functions can read.

Until then: run it on localhost or a trusted network, with synthetic
data, which is exactly what this project does.

## 11. Comparison with Alternatives

| Dimension | Teleport RPC (this) | Stored procedures | WASM modules | Edge functions |
|---|---|---|---|---|
| Code mobility | Source per request, interpreted | Installed in DB, invoked by name | Compiled module, deployed/cached | Deployed function, invoked by HTTP |
| Language | Python subset | SQL / PL/pgSQL etc. | Rust/C/Go/JS→WASM, any | JS/TS (usually) |
| Isolation | Toy AST interpreter, same process | DB engine's trust boundary; often privileged | Memory-safe sandbox, capability-based | V8 isolates / containers, provider-run |
| Startup cost | Parse+validate per request (µs–ms) | None (pre-installed) | Instantiate per call or pooled; module cached | Cold start ms–100s of ms |
| Data locality | Next to in-memory dataset | Inside the database, with indexes/planner | Wherever host embeds it; host provides data access | Near users, *far* from the database usually |
| State | None; pure function over snapshot | Full DB state, transactions | Host-defined imports | Stateless; external stores |
| Trust model | Caller code, weakly contained | Operator-vetted code only | Caller code, strongly contained | Operator's own code |
| Expressiveness | Arbitrary subset computation | SQL + procedural extensions | Arbitrary computation | Arbitrary, with network APIs |

- **Stored procedures** are teleport's closest relative — code at the
  data — but inverted trust: procedures are installed by the operator
  and invoked by name, gaining indexes, transactions, and the query
  planner, at the cost of deploy friction and a less general language.
  If the questions are known in advance, stored procedures (or plain
  SQL) win on every axis except ad-hoc flexibility.
- **WASM** is what teleport would be if it grew up: arbitrary caller
  code, real isolation, near-native speed, capability-scoped host
  access. The costs are a compile/deploy step, a heavier runtime, and
  an FFI boundary for row data. A WASM teleport (ship a module, host
  exposes rows) is the obvious production successor.
- **Edge functions** move code toward the *user*, not the data; they
  optimise latency-to-client and still fetch from a database behind
  them. Teleport optimises bytes-from-dataset. The two compose: an edge
  function could teleport a query to the data tier.
- **A query API / SQL** deserves mention: for filter/group/top-k over
  tabular data, a query engine with indexes and columnar storage beats
  shipping functions on bytes *and* latency. Teleport's edge is only
  where the computation is not expressible (or not yet expressed) as a
  query — custom scoring, odd aggregates, prototyping.

Honest summary: teleport RPC is a demonstration of code mobility and a
measurement of its byte/latency benefit against the naive baseline. It
is not a recommendation to replace a query engine, and its sandbox is
not a substitute for WASM-grade isolation.

## 12. Benchmark Methodology

`bench/bench.py` implements the contract benchmark; `bench/results.json`
is its output from a real run against the integrated core.

- **Workloads:** filter+count, group-by sum, top-k, percentile-ish
  aggregate — each a subset function (sources in `bench/bench.py`,
  validated against Section 7 by `tests/test_bench_contract.py`).
- **Sizes:** 1k / 10k / 100k rows (`--quick` = 1k only, 3 reps).
- **Modes:** teleport (source+args up, result down) vs fetch-raw
  (whole dataset down, same function run locally in the same sandbox).
  Fetch-only and local-compute times are reported separately so the
  transfer/compute split is visible.
- **Latency:** median of repetitions (15/9/5 by size), one untimed
  warmup per workload doubling as a correctness cross-check — teleport
  and local results must match, and a mismatch is recorded in the
  results, not hidden. Connect + HELLO are excluded; one connection is
  reused per size.
- **Bytes:** teleport from server `stats` (`bytes_in`/`bytes_out`) when
  provided, else estimated as the Section 5 frame; fetch-raw always
  estimated-frame because `fetch_raw()` returns rows only. Every figure
  records its source (`bytes_source`); estimates are never presented as
  measurements.
- **Args:** filter-count targets the most common region at a
  ~75th-percentile units threshold, chosen from one untimed discovery
  fetch per size, so selectivity is meaningful for any generator.

Caveats (also embedded in `results.json`): localhost latency excludes
real RTT/bandwidth, where teleport's advantage grows — byte counts are
the portable result. The fetch-raw baseline is naive JSON; columnar
encoding, compression, projection, or a query API would shrink it
greatly. Compute is the same interpreter on the same CPU both ways;
teleport avoids moving and re-parsing data, it does not make the
function itself faster. Results are small by construction; a function
returning most of the dataset gains nothing.

## 13. Versioning and Compatibility

- `protocol_version` is negotiated in HELLO/HELLO_ACK. Version 0.1
  servers accept any HELLO and reply with their version; a client that
  sees a major version it does not understand SHOULD disconnect.
- Adding message types, envelope fields, subset constructs, whitelisted
  builtins/methods, or error codes is backwards-compatible. Removing or
  redefining any of them, changing framing, or changing `bytes_in` /
  `bytes_out` direction semantics is a major-version change.
- Unknown envelope fields are ignored; unknown `type` values error.
  Unknown limit keys are ignored. This asymmetry is deliberate: fields
  are hints, types are commitments.

## 14. Open Issues / Integration Reconciliation

Points where the contract was silent and this spec chose; the
coordinator reconciles each against Slice A and amends this document if
the implementation differs:

1. Exact names: `Client.hello/teleport/fetch_raw`,
   `server.serve(port, dataset_size)`, `sandbox.run_function(source,
   rows, args)` — assumed per tasking; bench imports defensively with
   documented aliases and one clear error.
2. `stats.bytes_in` = client→server, `bytes_out` = server→client
   (Section 5.5), including the self-referential frame-size convention.
3. `FETCH_RAW`/`RAW_RESULT` message names and the disable switch
   (Section 5.7).
4. `STATS` request/response shape (Section 5.6).
5. `limits` key names (`max_steps`, `deadline_ms`, `max_result_bytes`)
   and clamp-don't-reject semantics (Section 5.4).
6. Step accounting definition and proportional builtin charges
   (Section 8.2); call-depth cap value; args/frame/JSON-depth caps.
7. Subset clarifications: assignment/augmented assignment/unpacking
   allowed; ternary, walrus, f-strings, parameter defaults excluded;
   tuple→array result conversion; identity comparisons restricted.
8. Whether `HELLO_ACK` advertises distinct region values (default: no).
9. Pipelining unsupported; sequential request/response per connection.

## 15. IANA Considerations

None. No port is registered; the server binds a caller-chosen port and
the client is told where to connect. No new media types, URI schemes,
or registries are created.

## 16. References

- RFC 2119 — Key words for use in RFCs to Indicate Requirement Levels.
- RFC 8174 — Ambiguity of Uppercase vs Lowercase in RFC 2119 Key Words.
- RFC 8259 — The JavaScript Object Notation (JSON) Data Interchange
  Format.
- Python `ast` module documentation — abstract syntax trees (the
  interpreter's input; client source is parsed, never executed).
- `CONTRACT.md` — binding build contract for this repository.

## Appendix A. Example Session

Frames shown as payloads only (length prefix omitted):

```json
→ {"type":"HELLO","id":0,"protocol_version":"0.1"}
← {"type":"HELLO_ACK","id":0,"protocol_version":"0.1",
   "dataset":{"size":10000,"schema":[...]},"limits":{...}}
→ {"type":"TELEPORT","id":1,
   "source":"def f(rows, region):\n    n = 0\n    for r in rows:\n        if r[\"region\"] == region:\n            n = n + 1\n    return n\n",
   "args":{"region":"north"}}
← {"type":"RESULT","id":1,"value":2513,
   "stats":{"bytes_in":231,"bytes_out":118,"steps":61244,
            "duration_ms":3.1,"dataset_size":10000,"result_bytes":4}}
→ {"type":"TELEPORT","id":2,
   "source":"def f(rows):\n    import os\n    return os.getcwd()\n",
   "args":{}}
← {"type":"ERROR","id":2,"code":"SANDBOX_REJECTED",
   "message":"imports are not in the subset"}
```

## Appendix B. Implementer Checklist

- [ ] Frame reader enforces max length before allocating; handles
      partial/coalesced TCP segments.
- [ ] JSON parse rejects non-objects, `NaN`/`Infinity`, excess depth.
- [ ] Source size checked before parse; exactly one `def f(rows, ...)`.
- [ ] Static validation rejects every non-subset node, non-whitelisted
      attribute, dunder, and undefined name before execution.
- [ ] Interpreter is tree-walking over `ast`; no `eval`/`exec`/`compile`
      of client source anywhere in the codebase.
- [ ] Methods dispatched by whitelist + receiver-type check, never
      `getattr` on host objects.
- [ ] Rows passed by copy/immutable view; dataset cannot be mutated.
- [ ] Step budget + deadline checked during execution; builtin work
      charged proportionally (or the gap documented).
- [ ] `**`, repetition, and int↔str conversions magnitude-capped.
- [ ] Result converted per 7.6 and size-capped on encoded bytes.
- [ ] Errors carry codes; messages leak no paths/reprs/addresses.
- [ ] Concurrency bounded; read timeouts set; FETCH_RAW disableable.
- [ ] Escape tests: dunder access, subclass tricks, format strings,
      name leakage, single-op bombs, exfiltration slicing (documented
      as *possible*, Section 10.2 — the test asserts behaviour, not
      safety).
