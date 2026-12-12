"use strict";
/* Teleport RPC demo: a function travels to the data.
   No external resources. Byte counters come from bench/results.json when
   that file is present and parseable; otherwise they are computed from a
   deterministic in-browser simulation and labelled illustrative. */

const PRESETS = {
  filter: {
    label: "filter + count",
    args: { region: "north", min_units: 10 },
    source:
`def f(rows, region, min_units):
    count = 0
    revenue = 0
    for row in rows:
        if row["region"] == region and row["units"] >= min_units:
            count += 1
            revenue += row["units"] * row["price_cents"]
    return {"region": region, "orders": count,
            "revenue_cents": revenue}
`,
    run(rows, args) {
      let count = 0, revenue = 0;
      for (const r of rows) {
        if (r.region === args.region && r.units >= args.min_units) {
          count += 1; revenue += r.units * r.price_cents;
        }
      }
      return { region: args.region, orders: count, revenue_cents: revenue };
    },
  },
  group: {
    label: "group-by sum",
    args: {},
    source:
`def f(rows):
    totals = {}
    for row in rows:
        region = row["region"]
        totals[region] = totals.get(region, 0) + \\
            row["units"] * row["price_cents"]
    return totals
`,
    run(rows) {
      const totals = {};
      for (const r of rows) {
        totals[r.region] = (totals[r.region] || 0) + r.units * r.price_cents;
      }
      return totals;
    },
  },
  topk: {
    label: "top-k",
    args: { k: 5 },
    source:
`def f(rows, k):
    units = {}
    for row in rows:
        product = row["product"]
        units[product] = units.get(product, 0) + row["units"]
    ranked = []
    for product in units:
        ranked.append([units[product], product])
    ranked = sorted(ranked, reverse=True)
    return ranked[:k]
`,
    run(rows, args) {
      const units = {};
      for (const r of rows) units[r.product] = (units[r.product] || 0) + r.units;
      return Object.entries(units)
        .map(([product, total]) => [total, product])
        .sort((a, b) => b[0] - a[0])
        .slice(0, args.k);
    },
  },
};

const REGIONS = ["north", "south", "east", "west", "central"];
const PRODUCTS = ["anvil", "bolt", "crate", "drill", "ember", "flask",
                  "gear", "hinge", "ingot", "jig", "keel", "lever"];
const encoder = new TextEncoder();
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

const $ = (id) => document.getElementById(id);
const els = {
  loading: $("loading"), app: $("app"), source: $("source"), size: $("size"),
  run: $("run"), status: $("status"), packet: $("packet"),
  packetLabel: $("packet-label"), dataset: $("dataset"),
  datasetRows: $("dataset-rows"), datasetBytes: $("dataset-bytes"),
  ledeRows: $("lede-rows"), result: $("result"),
  benchSource: $("bench-source"), verdict: $("verdict"),
  tpTotal: $("tp-total"), tpUp: $("tp-up"), tpDown: $("tp-down"), tpBar: $("tp-bar"),
  rawTotal: $("raw-total"), rawUp: $("raw-up"), rawDown: $("raw-down"), rawBar: $("raw-bar"),
};

let bench = null;          // parsed bench/results.json, or null
let datasetCache = {};     // size -> {rows, bytes}
let running = false;

function byteLen(text) { return encoder.encode(text).length; }
function fmt(n) { return n.toLocaleString("en-US"); }
function fmtBytes(n) {
  if (n < 1024) return `${fmt(n)} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MiB`;
}

/* Deterministic synthetic dataset, same shape as the server's:
   {id, region, product, units, price_cents, ts}. Seeded PRNG so the
   simulation (and its byte counts) are reproducible. */
function dataset(size) {
  if (datasetCache[size]) return datasetCache[size];
  let seed = 0x5eed1234;
  const rand = () => { // mulberry32
    seed |= 0; seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const rows = new Array(size);
  for (let i = 0; i < size; i++) {
    rows[i] = {
      id: i + 1,
      region: REGIONS[Math.floor(rand() * REGIONS.length)],
      product: PRODUCTS[Math.floor(rand() * PRODUCTS.length)],
      units: 1 + Math.floor(rand() * 20),
      price_cents: 99 + Math.floor(rand() * 9900),
      ts: 1700000000 + Math.floor(rand() * 31536000),
    };
  }
  const entry = { rows, bytes: byteLen(JSON.stringify(rows)) };
  datasetCache[size] = entry;
  return entry;
}

function currentPresetKey() {
  return document.querySelector('input[name="preset"]:checked').value;
}
function isEdited() {
  return els.source.value !== PRESETS[currentPresetKey()].source;
}

/* --- bench/results.json (slice B) --------------------------------------
   Schema-tolerant: look for per-workload teleport vs fetch-raw byte
   totals under the spellings a benchmark would plausibly use. Anything
   unrecognised falls back to illustrative numbers, never to a guess
   presented as measured. */
function pickNumber(obj, keys) {
  for (const k of keys) {
    if (obj && typeof obj[k] === "number" && obj[k] > 0) return obj[k];
  }
  return null;
}
function sideBytes(side) {
  if (typeof side === "number" && side > 0) return side;
  if (!side || typeof side !== "object") return null;
  const total = pickNumber(side, ["bytes_total", "total_bytes", "bytes", "total"]);
  if (total) return total;
  const up = pickNumber(side, ["bytes_up", "up_bytes", "bytes_sent", "request_bytes"]);
  const down = pickNumber(side, ["bytes_down", "down_bytes", "bytes_received", "response_bytes"]);
  if (up || down) return (up || 0) + (down || 0);
  return null;
}
function workloadBytes(w) {
  if (!w || typeof w !== "object") return null;
  const tp = sideBytes(w.teleport) ??
    pickNumber(w, ["teleport_bytes", "teleport_total_bytes"]);
  const raw = sideBytes(w.fetch_raw ?? w.fetchRaw ?? w.raw ?? w.fetch) ??
    pickNumber(w, ["fetch_raw_bytes", "fetch_bytes", "raw_bytes", "fetch_total_bytes"]);
  return tp && raw ? { teleport: tp, raw } : null;
}
function benchFor(presetKey) {
  if (!bench) return null;
  const pools = [];
  if (Array.isArray(bench)) pools.push(...bench);
  if (Array.isArray(bench.workloads)) pools.push(...bench.workloads);
  if (bench.workloads && typeof bench.workloads === "object" && !Array.isArray(bench.workloads)) {
    for (const [name, w] of Object.entries(bench.workloads)) pools.push({ name, ...w });
  }
  if (bench.results && Array.isArray(bench.results)) pools.push(...bench.results);
  const aliases = {
    filter: ["filter", "count"],
    group: ["group", "sum", "aggregate"],
    topk: ["top", "topk", "top_k", "top-k"],
  }[presetKey];
  for (const w of pools) {
    const name = String(w.name || w.workload || w.id || "").toLowerCase();
    if (aliases.some((a) => name.includes(a))) {
      const found = workloadBytes(w);
      if (found) return found;
    }
  }
  return workloadBytes(bench); // single-workload file
}

async function loadBench() {
  for (const path of ["../bench/results.json", "bench/results.json"]) {
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 1500);
      const res = await fetch(path, { signal: ctrl.signal });
      clearTimeout(timer);
      if (res.ok) return await res.json();
    } catch (_) { /* absent or unreachable: illustrative numbers */ }
  }
  return null;
}

/* --- counters ----------------------------------------------------------- */
function simulatedCounts() {
  const preset = PRESETS[currentPresetKey()];
  const size = Number(els.size.value);
  const data = dataset(size);
  const result = preset.run(data.rows, preset.args);
  const up = byteLen(els.source.value) + byteLen(JSON.stringify(preset.args));
  const down = byteLen(JSON.stringify(result));
  const rawUp = byteLen(JSON.stringify({ dataset: size }));
  return {
    result,
    teleportUp: up, teleportDown: down, teleport: up + down,
    rawUp, rawDown: data.bytes, raw: rawUp + data.bytes,
    datasetBytes: data.bytes,
  };
}

function countUp(el, target) {
  if (reducedMotion.matches) { el.textContent = fmt(target); return; }
  const start = performance.now(), dur = 600;
  const tick = (now) => {
    const p = Math.min(1, (now - start) / dur);
    el.textContent = fmt(Math.round(target * (1 - Math.pow(1 - p, 3))));
    if (p < 1) requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}

function renderCounters(counts, measured) {
  countUp(els.tpTotal, counts.teleport);
  countUp(els.rawTotal, counts.raw);
  els.tpUp.textContent = fmtBytes(counts.teleportUp);
  els.tpDown.textContent = fmtBytes(counts.teleportDown);
  els.rawUp.textContent = fmtBytes(counts.rawUp);
  els.rawDown.textContent = fmtBytes(counts.rawDown);
  const max = Math.max(counts.teleport, counts.raw, 1);
  els.tpBar.style.width = `${Math.max(1.5, (counts.teleport / max) * 100)}%`;
  els.rawBar.style.width = `${(counts.raw / max) * 100}%`;
  const ratio = counts.raw / Math.max(1, counts.teleport);
  els.verdict.textContent = ratio >= 1.05
    ? `Teleport moves about ${ratio >= 100 ? fmt(Math.round(ratio)) : ratio.toFixed(1)}× fewer bytes for this workload.`
    : "For this workload the two are comparable — teleport wins when the dataset is large and the answer is small.";
  els.benchSource.textContent = measured
    ? "Measured numbers from bench/results.json (localhost; see SPEC/bench for methodology)."
    : "Illustrative numbers: bench/results.json not found, so these are computed " +
      "from a deterministic in-browser simulation of the same dataset shape.";
}

function refreshCounts() {
  const counts = simulatedCounts();
  const measured = benchFor(currentPresetKey());
  if (measured) {
    // Keep the simulated up/down split visible, scale totals to measured.
    renderCounters({
      ...counts,
      teleport: measured.teleport, raw: measured.raw,
    }, true);
  } else {
    renderCounters(counts, false);
  }
  const size = Number(els.size.value);
  els.datasetRows.textContent = fmt(size);
  els.ledeRows.textContent = fmt(size);
  els.datasetBytes.textContent = fmtBytes(counts.datasetBytes);
  return counts;
}

/* --- dataset visual ----------------------------------------------------- */
function renderDataset() {
  const cells = 240;
  let seed = 42;
  const rand = () => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed / 2147483648; };
  els.dataset.replaceChildren();
  for (let i = 0; i < cells; i++) {
    const cell = document.createElement("i");
    if (rand() < 0.16) cell.className = "hot";
    els.dataset.append(cell);
  }
}
function scanDataset(on) {
  for (const cell of els.dataset.children) {
    cell.classList.toggle("scan", on && !cell.classList.contains("hot"));
  }
}

/* --- the trip ----------------------------------------------------------- */
function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, reducedMotion.matches ? 0 : ms));
}
async function flyPacket(label, returning) {
  els.packetLabel.textContent = label;
  els.packet.classList.toggle("returning", returning);
  els.packet.hidden = false;
  const from = returning ? "96%" : "4%";
  const to = returning ? "4%" : "96%";
  if (reducedMotion.matches || !els.packet.animate) {
    els.packet.style.left = to;
    await sleep(0);
    return;
  }
  els.packet.style.left = from;
  const anim = els.packet.animate(
    [{ left: from }, { left: to }],
    { duration: 950, easing: "cubic-bezier(.45,.05,.35,1)", fill: "forwards" },
  );
  await anim.finished.catch(() => {});
  els.packet.style.left = to;
}

async function runDemo() {
  if (running) return;
  running = true;
  els.run.disabled = true;
  const preset = PRESETS[currentPresetKey()];
  const counts = refreshCounts();
  try {
    els.status.textContent =
      `Teleporting ƒ (${fmtBytes(counts.teleportUp)} of source + args) to the server…`;
    await flyPacket(`ƒ · ${fmtBytes(counts.teleportUp)}`, false);
    els.status.textContent =
      `Running beside ${fmt(Number(els.size.value))} rows in the sandbox — the rows stay put.`;
    scanDataset(true);
    await sleep(750);
    scanDataset(false);
    els.result.textContent = JSON.stringify(counts.result, null, 2) +
      (isEdited()
        ? "\n\n(note: source was edited — this static demo shows the " +
          `${preset.label} preset's simulated result; the real server ` +
          "would run your edited function in its sandbox.)"
        : "");
    els.status.textContent = `Result on its way back: ${fmtBytes(counts.teleportDown)}.`;
    await flyPacket(`result · ${fmtBytes(counts.teleportDown)}`, true);
    els.status.textContent =
      `Done. ${fmtBytes(counts.teleport)} crossed the wire instead of ` +
      `${fmtBytes(counts.raw)} to fetch the raw dataset.`;
  } finally {
    els.packet.hidden = true;
    els.run.disabled = false;
    running = false;
  }
}

/* --- wiring ------------------------------------------------------------- */
function applyPreset() {
  els.source.value = PRESETS[currentPresetKey()].source;
  refreshCounts();
  els.status.textContent = `Ready — ${PRESETS[currentPresetKey()].label} preset loaded.`;
}

document.querySelectorAll('input[name="preset"]').forEach((radio) => {
  radio.addEventListener("change", applyPreset);
});
els.size.addEventListener("change", () => { renderDataset(); refreshCounts(); });
els.source.addEventListener("input", refreshCounts);
els.run.addEventListener("click", runDemo);
els.source.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key === "Enter") runDemo();
});

(async function init() {
  renderDataset();
  els.source.value = PRESETS.filter.source;
  refreshCounts();               // illustrative first, never a blank page
  bench = await loadBench();     // upgrade to measured numbers if present
  if (bench) refreshCounts();
  els.app.setAttribute("aria-busy", "false");
  els.loading.classList.add("done");
  setTimeout(() => els.loading.remove(), reducedMotion.matches ? 0 : 400);
})();
