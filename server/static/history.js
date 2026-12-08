/* History view: daily summaries from the SQLite store. Loaded after app.js,
   so it shares its formatting helpers and tooltip element. */
"use strict";

const HIST = { days: 30, data: null, loading: false, error: "" };

/* ---------------- chart primitives ---------------- */

const CH_W = 320, CH_H = 64;
const SVGNS = "http://www.w3.org/2000/svg";

function chartFrame(titleText, rightText) {
  const wrap = el("div", "chart");
  const cap = el("div", "cap");
  cap.appendChild(el("span", null, titleText || ""));
  cap.appendChild(el("span", null, rightText || ""));
  wrap.appendChild(cap);
  return wrap;
}

function svgEl(h) {
  const svg = document.createElementNS(SVGNS, "svg");
  svg.setAttribute("class", "hchart");
  svg.setAttribute("viewBox", `0 0 ${CH_W} ${h}`);
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("role", "img");
  return svg;
}

function attachHover(wrap, svg, n, xAt, yAt, describe) {
  const tip = $("#tip");
  const xh = el("div", "xhair"); xh.style.opacity = "0";
  const dot = el("div", "dot");
  wrap.appendChild(xh); wrap.appendChild(dot);
  const move = (ev) => {
    const r = svg.getBoundingClientRect(), w = wrap.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
    const i = Math.min(n - 1, Math.max(0, Math.round(frac * (n - 1))));
    const info = describe(i);
    if (!info) return;
    xh.style.opacity = "1";
    xh.style.left = (xAt(i) / CH_W) * r.width + "px";
    xh.style.top = (r.top - w.top) + "px";
    xh.style.height = r.height + "px";
    const y = yAt(i);
    if (y === null) { dot.style.opacity = "0"; }
    else {
      dot.style.left = (xAt(i) / CH_W) * r.width + "px";
      dot.style.top = (r.top - w.top) + (y / CH_H) * r.height + "px";
      dot.style.opacity = "1";
    }
    tip.innerHTML = "";
    tip.appendChild(el("div", "tt", info.title));
    (info.rows || []).forEach((row) => {
      const d = el("div", "tv");
      if (row.swatch) {
        const sw = el("span", "tsw"); sw.style.background = row.swatch; d.appendChild(sw);
      }
      d.appendChild(document.createTextNode(row.text));
      tip.appendChild(d);
    });
    tip.style.opacity = "1";
    const tw = tip.getBoundingClientRect();
    tip.style.left = Math.min(window.innerWidth - tw.width - 8, Math.max(8, ev.clientX + 12)) + "px";
    tip.style.top = Math.max(8, ev.clientY - tw.height - 12) + "px";
  };
  const leave = () => { tip.style.opacity = "0"; xh.style.opacity = "0"; dot.style.opacity = "0"; };
  svg.addEventListener("mousemove", move);
  svg.addEventListener("mouseleave", leave);
  svg.addEventListener("touchmove", (e) => { if (e.touches[0]) move(e.touches[0]); }, { passive: true });
  svg.addEventListener("touchend", leave);
}

/** Multi-series daily line. Series: [{key,label,color,values:[num|null]}] */
function lineChart(days, series, opts = {}) {
  const wrap = chartFrame(opts.title, opts.right);
  const n = days.length;
  const svg = svgEl(CH_H);
  const all = series.flatMap((s) => s.values).filter((v) => v !== null && v !== undefined);
  const max = opts.max !== undefined ? opts.max : Math.max(1, ...all) * 1.15;
  const x = (i) => (n <= 1 ? CH_W / 2 : (i / (n - 1)) * CH_W);
  const y = (v) => CH_H - 3 - (v / (max || 1)) * (CH_H - 8);

  series.forEach((s) => {
    let d = "", started = false;
    s.values.forEach((v, i) => {
      if (v === null || v === undefined) { started = false; return; }
      d += `${started ? "L" : "M"}${x(i).toFixed(2)},${y(v).toFixed(2)} `;
      started = true;
    });
    if (!d) return;
    const path = document.createElementNS(SVGNS, "path");
    path.setAttribute("d", d.trim());
    path.setAttribute("fill", "none");
    path.setAttribute("stroke", s.color);
    path.setAttribute("stroke-width", "2");
    path.setAttribute("stroke-linejoin", "round");
    path.setAttribute("stroke-linecap", "round");
    path.setAttribute("vector-effect", "non-scaling-stroke");
    if (s.dashed) path.setAttribute("stroke-dasharray", "1 3");
    svg.appendChild(path);
  });
  svg.setAttribute("aria-label",
    `${opts.title}: ${series.map((s) => s.label).join(" and ")} over ${n} days`);
  wrap.appendChild(svg);
  attachHover(wrap, svg, n,
    (i) => x(i),
    (i) => { const v = series[0].values[i]; return v === null || v === undefined ? null : y(v); },
    (i) => ({
      title: days[i],
      rows: series.map((s) => ({
        swatch: s.color,
        text: `${s.label}: ${s.values[i] === null || s.values[i] === undefined ? "–" : (opts.fmt || fmt1)(s.values[i]) + (opts.unit || "")}`,
      })),
    }));
  return wrap;
}

/** Daily bars: thin marks, 2px surface gaps, 4px rounded cap on the data end.
 *
 * The viewBox is stretched horizontally (preserveAspectRatio="none"), so bar
 * width and corner radius are fixed up in real pixels once the chart is in the
 * DOM — otherwise a 4px radius renders as a 35px capsule and "thin" means
 * nothing. Same reason there is no <text> in here: it would be stretched too.
 */
function barChart(days, values, opts = {}) {
  const wrap = chartFrame(opts.title, opts.right);
  const n = days.length;
  const svg = svgEl(CH_H);
  const max = opts.max !== undefined ? opts.max : Math.max(1, ...values.filter((v) => v != null)) * 1.15;
  const band = CH_W / Math.max(1, n);
  const color = opts.color || "var(--s1)";
  const rects = [];
  values.forEach((v, i) => {
    if (v === null || v === undefined) return;
    const h = v > 0 ? Math.max(1.5, (v / (max || 1)) * (CH_H - 6)) : 0;
    if (!h) return;
    const rect = document.createElementNS(SVGNS, "rect");
    rect.setAttribute("y", (CH_H - 2 - h).toFixed(2));
    rect.setAttribute("height", h.toFixed(2));
    rect.setAttribute("fill", color);
    rect.dataset.i = String(i);
    rect.dataset.h = String(h);
    svg.appendChild(rect);
    rects.push(rect);
  });
  svg.setAttribute("aria-label", `${opts.title}: ${n} daily values`);
  wrap.appendChild(svg);

  const fit = () => {
    const px = svg.getBoundingClientRect().width;
    if (!px) return;
    const sx = px / CH_W;                       // viewBox units per pixel
    const bandPx = px / Math.max(1, n);
    const bwPx = Math.min(24, Math.max(1.5, bandPx - 2));   // 2px gap, 24px cap
    const bw = bwPx / sx;
    rects.forEach((r) => {
      const i = Number(r.dataset.i), h = Number(r.dataset.h);
      r.setAttribute("x", (i * band + (band - bw) / 2).toFixed(2));
      r.setAttribute("width", bw.toFixed(2));
      r.setAttribute("rx", (Math.min(4, bwPx / 2) / sx).toFixed(2));
      r.setAttribute("ry", Math.min(4, h / 2).toFixed(2));
    });
  };
  requestAnimationFrame(fit);
  window.addEventListener("resize", fit, { passive: true });

  attachHover(wrap, svg, n,
    (i) => i * band + band / 2,
    () => null,
    (i) => ({
      title: days[i],
      rows: [{ swatch: color,
               text: `${opts.label || "value"}: ${values[i] == null ? "–" : (opts.fmt || fmtCompact)(values[i])}${opts.unit || ""}` }],
    }));
  return wrap;
}

function legendRow(items) {
  const l = el("div", "hlegend");
  items.forEach((it) => {
    const k = el("span", "lk");
    const sw = el("span", "lsw"); sw.style.background = it.color;
    k.appendChild(sw); k.appendChild(document.createTextNode(it.label));
    l.appendChild(k);
  });
  return l;
}

/* ---------------- data shaping ---------------- */

function dayRange(rows, todayRows) {
  const set = new Set(rows.map((r) => r.day));
  (todayRows || []).forEach((r) => set.add(r.day));
  return [...set].sort();
}

function seriesFor(days, rows, node, field) {
  const byDay = new Map(rows.filter((r) => r.node === node).map((r) => [r.day, r[field]]));
  return days.map((d) => (byDay.has(d) ? byDay.get(d) : null));
}

function sumByDayNode(rows, days, node, field) {
  const acc = new Map(days.map((d) => [d, null]));
  rows.filter((r) => r.node === node).forEach((r) => {
    acc.set(r.day, (acc.get(r.day) || 0) + (r[field] || 0));
  });
  return days.map((d) => acc.get(d));
}

/* ---------------- render ---------------- */

function renderHistory(payload) {
  const root = $("#history");
  root.innerHTML = "";

  // The machine switch applies here too, by each machine's current role.
  const keep = ROLE === "all" ? null : roleNames();
  const mine = (rows) => (keep ? rows.filter((r) => keep.has(r.node)) : rows);
  const nodeRows = mine([...payload.nodes, ...((payload.today && payload.today.nodes) || [])]);
  const epRows = mine([...payload.endpoints, ...((payload.today && payload.today.endpoints) || [])]);
  const modelRows = mine([...payload.models, ...((payload.today && payload.today.models) || [])]);
  const days = dayRange(nodeRows);
  const todayStr = (payload.today && payload.today.nodes[0] && payload.today.nodes[0].day) || "";

  /* --- controls --- */
  const bar = el("div", "hbar");
  const seg = el("div", "seg");
  [7, 30, 90, 365].forEach((d) => {
    const b = el("button", "btn", d === 365 ? "1y" : `${d}d`);
    b.setAttribute("aria-pressed", String(HIST.days === d));
    b.addEventListener("click", () => { HIST.days = d; loadHistory(); });
    seg.appendChild(b);
  });
  bar.appendChild(seg);
  bar.appendChild(el("span", "spacer"));
  const st = payload.stats || {};
  bar.appendChild(el("span", "dim",
    `${st.days_stored || 0} day${st.days_stored === 1 ? "" : "s"} stored` +
    (st.first_day ? ` · ${st.first_day} → ${st.last_day || todayStr}` : "") +
    ` · ${((st.size_bytes || 0) / 1048576).toFixed(1)} MB`));
  root.appendChild(bar);

  if (!days.length) {
    const empty = el("div", "card hempty");
    empty.appendChild(el("div", "t", "No history yet"));
    empty.appendChild(el("div", "dim",
      "The first daily summary is written just after midnight. Today's numbers appear here as they accumulate."));
    root.appendChild(empty);
    return;
  }

  /* --- fleet totals --- */
  const totals = {
    tokens: epRows.reduce((a, r) => a + (r.gen_tokens || 0), 0),
    prompt: epRows.reduce((a, r) => a + (r.prompt_tokens || 0), 0),
    uptime: nodeRows.length
      ? nodeRows.reduce((a, r) => a + (r.uptime_pct || 0), 0) / nodeRows.length : null,
    outages: nodeRows.reduce((a, r) => a + (r.outages || 0), 0),
    // Time the GPUs were actually working. A peak saturates at 100% on the
    // first prompt; busy time grows with real use and compares across periods.
    // Days recorded before agent 1.7.0 have no busy %: the sampler never ran.
    // Those are estimated from mean utilization × time, and the tile says so.
    busyH: nodeRows.reduce((a, r) => {
      const pct = r.busy_pct ?? r.util_mean;
      return a + (pct == null ? 0 : (pct / 100) * (r.covered_s || 0));
    }, 0) / 3600,
    seenH: nodeRows.reduce((a, r) =>
      a + ((r.busy_pct ?? r.util_mean) == null ? 0 : (r.covered_s || 0)), 0) / 3600,
    estH: nodeRows.reduce((a, r) =>
      a + (r.busy_pct == null && r.util_mean != null ? (r.covered_s || 0) : 0), 0) / 3600,
  };
  const fleetTokens = days.map((d) =>
    epRows.filter((r) => r.day === d).reduce((a, r) => a + (r.gen_tokens || 0), 0));

  const top = el("div", "card hfleet");
  const head = el("div", "hhead");
  head.appendChild(el("div", "t", "Fleet totals"));
  head.appendChild(el("span", "spacer"));
  head.appendChild(el("span", "dim", `${days.length} day${days.length === 1 ? "" : "s"} shown`));
  top.appendChild(head);

  const tiles = el("div", "htiles");
  const tile = (label, value, unit, foot) => {
    const c = el("div", "htile");
    c.appendChild(el("div", "label", label));
    const v = el("div", "val"); v.appendChild(document.createTextNode(value));
    if (unit) v.appendChild(el("span", "unit", unit));
    c.appendChild(v);
    if (foot) c.appendChild(el("div", "foot", foot));
    tiles.appendChild(c);
  };
  tile("Tokens generated", fmtCompact(totals.tokens), null,
    `${fmtCompact(totals.prompt)} prompt tokens in`);
  tile("Mean uptime", totals.uptime === null ? "–" : fmt1(totals.uptime), "%",
    `${fmtInt(totals.outages)} outage${totals.outages === 1 ? "" : "s"} recorded`);
  // Under an hour of data (a fresh install) reads in minutes, not "0 hours".
  const hrs = (h) => (h < 1 ? [String(Math.round(h * 60)), " machine-min"]
    : [h < 10 ? fmt1(h) : fmtCompact(h), " machine-hours"]);
  const [bv, bu] = hrs(totals.busyH);
  const sv = hrs(totals.seenH);
  tile("GPU busy time", bv, bu,
    totals.seenH ? `${fmt1(totals.busyH / totals.seenH * 100)}% of ${sv[0]}${sv[1].replace("machine-", "")} observed` +
      (totals.estH ? ` · ${totals.estH >= totals.seenH - 0.01 ? "all" : fmt1(totals.estH / totals.seenH * 100) + "%"}` +
        " estimated from utilization (agents before 1.7.0)" : "")
      : "no GPU data yet");
  tile("Machines with data", String(new Set(nodeRows.map((r) => r.node)).size), null,
    `${new Set(modelRows.map((r) => r.model)).size} distinct models seen`);
  top.appendChild(tiles);
  top.appendChild(barChart(days, fleetTokens, {
    title: "Generation tokens per day · " + (ROLE === "all" ? "whole fleet" : ROLE === "llm" ? "LLM machines" : "GPU-compute machines"), label: "tokens", fmt: fmtCompact,
    right: `${fmtCompact(fleetTokens[fleetTokens.length - 1] || 0)} today so far`,
  }));
  root.appendChild(top);

  /* --- one panel per machine (small multiples) --- */
  const order = payload.node_order || [];
  const names = [...new Set(nodeRows.map((r) => r.node))]
    .sort((a, b) => (order.indexOf(a) + 1 || 99) - (order.indexOf(b) + 1 || 99));

  const legend = legendRow([
    { label: "mean utilization", color: "var(--s1)" },
    { label: "peak utilization", color: "var(--s2)" },
  ]);
  legend.classList.add("toplegend");
  root.appendChild(legend);

  names.forEach((name) => {
    const rows = nodeRows.filter((r) => r.node === name);
    const card = el("div", "card hnode");
    const h = el("div", "hhead");
    h.appendChild(el("div", "t", name));
    h.appendChild(el("span", "spacer"));
    const tokens = epRows.filter((r) => r.node === name)
      .reduce((a, r) => a + (r.gen_tokens || 0), 0);
    const meanUp = rows.length
      ? rows.reduce((a, r) => a + (r.uptime_pct || 0), 0) / rows.length : null;
    h.appendChild(el("span", "dim",
      `${fmtCompact(tokens)} tokens · ${meanUp === null ? "–" : fmt1(meanUp)}% up · ` +
      `peak ${fmt1(Math.max(0, ...rows.map((r) => r.util_peak || 0)))}%`));
    card.appendChild(h);

    const meanS = seriesFor(days, nodeRows, name, "util_mean");
    const peakS = seriesFor(days, nodeRows, name, "util_peak");
    const tokS = sumByDayNode(epRows, days, name, "gen_tokens");
    const upS = seriesFor(days, nodeRows, name, "uptime_pct");
    const last = (arr) => { for (let i = arr.length - 1; i >= 0; i--) if (arr[i] != null) return arr[i]; return null; };

    const grid = el("div", "hgrid");
    grid.appendChild(lineChart(days, [
      { label: "mean", color: "var(--s1)", values: meanS },
      { label: "peak", color: "var(--s2)", values: peakS },
    ], { title: "GPU utilization", unit: "%", max: 100,
         right: last(meanS) == null ? "" : `${fmt1(last(meanS))}% / ${fmt1(last(peakS))}% peak` }));
    grid.appendChild(barChart(days, tokS, {
      title: "Tokens generated", label: "tokens", fmt: fmtCompact,
      right: last(tokS) == null ? "" : `${fmtCompact(last(tokS))} latest`,
    }));
    grid.appendChild(lineChart(days, [
      { label: "uptime", color: "var(--s1)", values: upS },
    ], { title: "Availability", unit: "%", max: 100,
         right: last(upS) == null ? "" : `${fmt1(last(upS))}% latest` }));
    card.appendChild(grid);
    root.appendChild(card);
  });

  /* --- models seen --- */
  const byModel = new Map();
  modelRows.forEach((r) => {
    const k = `${r.node}|${r.model}`;
    const m = byModel.get(k) || { node: r.node, model: r.model, engine: r.engine,
                                  served: 0, resident: 0, vram: 0, days: new Set() };
    m.served += r.served_s || 0;
    m.resident += r.resident_s || 0;
    m.vram = Math.max(m.vram, r.vram_peak_mib || 0);
    m.days.add(r.day);
    byModel.set(k, m);
  });
  if (byModel.size) {
    const card = el("div", "card");
    const h = el("div", "hhead");
    h.appendChild(el("div", "t", "Models seen"));
    h.appendChild(el("span", "spacer"));
    h.appendChild(el("span", "dim", `${byModel.size} model/machine pairs`));
    card.appendChild(h);
    const wrap = el("div", "tvwrap");
    const t = el("table");
    t.innerHTML = `<thead><tr><th>Machine</th><th>Model</th><th>Engine</th>
      <th class="num">Days</th><th class="num">Hours offered</th>
      <th class="num">Hours resident</th><th class="num">Peak VRAM</th></tr></thead>`;
    const tb = el("tbody");
    [...byModel.values()]
      .sort((a, b) => b.resident - a.resident || b.served - a.served)
      .forEach((m) => {
        const tr = el("tr");
        tr.appendChild(el("td", null, m.node));
        tr.appendChild(el("td", "model", m.model));
        tr.appendChild(el("td", "dim", ENGINE_LABEL[m.engine] || m.engine || "–"));
        tr.appendChild(el("td", "num", String(m.days.size)));
        tr.appendChild(el("td", "num", fmt1(m.served / 3600)));
        tr.appendChild(el("td", "num", m.resident ? fmt1(m.resident / 3600) : "–"));
        tr.appendChild(el("td", "num", m.vram ? gib(m.vram) : "–"));
        tb.appendChild(tr);
      });
    t.appendChild(tb); wrap.appendChild(t); card.appendChild(wrap);
    root.appendChild(card);
  }
}

async function loadHistory() {
  const root = $("#history");
  if (!HIST.data) root.innerHTML = '<div class="card hempty"><div class="dim">Loading history…</div></div>';
  HIST.loading = true;
  try {
    const r = await fetch(`api/daily?days=${HIST.days}`, { cache: "no-store" });
    if (r.status === 404) {
      root.innerHTML = "";
      const c = el("div", "card hempty");
      c.appendChild(el("div", "t", "History database is off"));
      c.appendChild(el("div", "dim",
        'Set  database: "./fleet-history.db"  in config.yaml and restart the dashboard.'));
      root.appendChild(c);
      return;
    }
    if (!r.ok) throw new Error("HTTP " + r.status);
    HIST.data = await r.json();
    renderHistory(HIST.data);
  } catch (err) {
    root.innerHTML = "";
    const c = el("div", "card hempty");
    c.appendChild(el("div", "t", "Could not load history"));
    c.appendChild(el("div", "dim", String(err.message || err)));
    root.appendChild(c);
  } finally {
    HIST.loading = false;
  }
}
