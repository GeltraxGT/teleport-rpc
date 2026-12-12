# Teleport RPC

**Code moves to the data, not data to code.**

![Demo](docs/screenshots/demo.gif)

**Live demo:** https://geltraxgt.github.io/teleport-rpc/ ·
**Spec:** [SPEC.md](SPEC.md) (RFC-style)

Instead of downloading a dataset to compute over it, the client ships a
small function to the server. It executes in a sandboxed interpreter right
next to the data, and only the result travels back.

```python
def f(rows, region):
    total = 0
    count = 0
    for row in rows:
        if row["region"] == region:
            total += row["units"] * row["price_cents"]
            count += 1
    return {"region": region, "orders": count, "revenue_cents": total}
```

Against 10,000 rows that function is ~255 bytes up and ~139 bytes back.
Fetching the dataset first is ~948 KB down. (Measured below.)

## How it works

- **Wire protocol:** TCP, 4-byte big-endian length + UTF-8 JSON frames.
  `HELLO/HELLO_ACK`, `TELEPORT`, `RESULT`, `ERROR`, `STATS`, plus
  `FETCH_RAW` as the benchmark baseline extension.
- **Sandbox:** a tree-walking interpreter over Python's `ast` — client
  source is never `eval`/`exec`ed. Static validation rejects imports,
  attribute access outside a method whitelist, dunders, classes,
  try/with/yield and more, even in dead code. Limits: step budget,
  wall-clock deadline, result/source size caps, recursion depth, plus
  allocation-bomb caps. The dataset is handed over as a frozen view, so
  teleported code cannot mutate shared state.
- **Dataset:** deterministic seeded synthetic sales rows
  (`id, region, product, units, price_cents, ts`), 1k/10k/100k server-side.

## Quickstart

```bash
./bin/teleport demo --size 10000     # in-process server + client round trip
./bin/teleport serve --port 8765 --size 100000
./bin/teleport run my_function.py --args '{"region": "north"}'
python3 bench/bench.py               # reproduce the benchmark
```

## Benchmark vs fetch-raw

Real run, localhost, median latency; fetch-raw = download every row as
JSON then run the same function locally in the same sandbox. Full data and
methodology in [bench/results.json](bench/results.json).

| Rows | Workload | Teleport | Fetch-raw | Bytes: teleport vs raw |
|---:|---|---:|---:|---:|
| 1,000 | filter-count | 4.9 ms | 10.6 ms | 370 B vs 93,990 B |
| 10,000 | filter-count | 39.9 ms | 76.8 ms | 371 B vs 948,285 B |
| 10,000 | group-by-sum | 89.8 ms | 113.5 ms | 398 B vs 948,285 B |
| 100,000 | filter-count | 402 ms | 790 ms | 374 B vs 9,578,736 B |
| 100,000 | group-by-sum | 827 ms | 1,257 ms | 405 B vs 9,578,736 B |
| 100,000 | top-k | 982 ms | 1,380 ms | 438 B vs 9,578,736 B |

Honest reading: **bytes are the portable result** — teleport traffic is
~constant (~400 B) while fetch-raw grows with the dataset (~25,000× less
at 100k rows). Latency here is dominated by the pure-Python interpreter on
both sides and excludes real network RTT/bandwidth, which is exactly where
teleport wins more; treat latency ratios as a lower bound. The fetch-raw
baseline is naive row JSON — columnar/compressed transfer would narrow the
byte gap, not close it for selective aggregates.

## Honest limits

- **Toy sandbox, not production isolation.** An interpreter bug is host
  RCE; there is no memory cap, no auth, no encryption, and result-size
  caps still allow data exfiltration a few calls at a time. SPEC.md
  attacks the design in detail. Real systems use WASM, isolates, or
  stored procedures with proper review.
- Restricted Python subset only; JSON values only across the wire.
- Single server, in-memory dataset, no persistence or replication.
- Pure-Python interpreter speed (~0.4–1.0 s for 100k-row scans here).

## What it could become

WASM-compiled teleported functions with real isolation, capability-scoped
dataset views (row/column ACLs enforced by the sandbox), result caching
keyed by function hash, streaming partial aggregates, and a Bolt-format
payload instead of JSON frames.

Crazy Concepts / out-of-box connections series. MIT licence.
