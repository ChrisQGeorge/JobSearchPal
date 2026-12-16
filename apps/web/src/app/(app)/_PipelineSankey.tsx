"use client";

// Sankey of every job's path through the pipeline, over its whole status
// history (GET /api/v1/metrics/pipeline-flow). The server groups jobs by
// identical (entry, path, outcome); filters that only reshape the picture
// (starting step, detail level, open jobs) are applied here.

import { useEffect, useMemo, useState } from "react";
import { api, ApiError } from "@/lib/api";

type Group = { entry: "found" | "recruiter" | "later"; path: string[]; outcome: string; n: number };
type FlowOut = { total: number; groups: Group[]; sources: Array<{ source: string; count: number }> };

// Dark-surface categorical steps (validated set); fixed per entity so a
// filter never repaints a survivor.
const C = {
  blue: "#338ced",
  violet: "#9887ef",
  aqua: "#00a888",
  green: "#0aac23",
  red: "#eb6263",
  orange: "#e76624",
  gray: "#8a94a6",
  grayDim: "#5d6577",
};

const STEP: Record<string, { label: string; rank: number; color: string }> = {
  found: { label: "Job found", rank: 0, color: C.blue },
  interested: { label: "Interested", rank: 1, color: C.blue },
  recruiter: { label: "Recruiter", rank: 1, color: C.violet },
  later: { label: "Added later", rank: 1, color: C.aqua },
  applied: { label: "Applied", rank: 2, color: C.blue },
  responded: { label: "Responded", rank: 3, color: C.blue },
  screening: { label: "Screening", rank: 4, color: C.blue },
  assessment: { label: "Assessment", rank: 5, color: C.blue },
  heard: { label: "Heard back", rank: 3, color: C.blue },
  interviewing: { label: "Interview", rank: 6, color: C.blue },
  offer: { label: "Offer", rank: 7, color: C.blue },
};
const STEP_ORDER = ["found", "interested", "recruiter", "later", "applied", "responded", "heard", "screening", "assessment", "interviewing", "offer"];

const OUTCOME: Record<string, { label: string; color: string }> = {
  open: { label: "Still open", color: C.grayDim },
  won: { label: "Won", color: C.green },
  lost: { label: "Lost", color: C.red },
  ghosted: { label: "Ghosted", color: C.orange },
  withdrawn: { label: "Withdrawn", color: C.gray },
  not_interested: { label: "Not interested", color: C.gray },
  archived_auto: { label: "Auto-archived", color: C.gray },
  archived: { label: "Archived by you", color: C.gray },
};
const OUTCOME_ORDER = Object.keys(OUTCOME);

const SIMPLE: Record<string, string> = { responded: "heard", screening: "heard", assessment: "heard" };

type StartAt = "found" | "interested" | "applied";
type Node = { id: string; col: number; label: string; color: string; kind: "step" | "outcome"; inV: number; outV: number; x: number; y: number; h: number; order: number };
type Link = { s: string; t: string; n: number; sy: number; ty: number; w: number };

const W = 1100;
const H = 440;
const NODE_W = 12;
const PAD = 12;
const LABEL_ROOM = 120;
// Floors so small stages stay visible and labelled next to the big
// never-applied mass; counts are always printed, so nothing is misread.
const MIN_NODE = 13;
const MIN_LINK = 2;

export function build(groups: Group[], startAt: StartAt, detailed: boolean, showOpen: boolean) {
  const nodes = new Map<string, Node>();
  const links = new Map<string, Link>();
  let jobs = 0;
  const node = (id: string, col: number, label: string, color: string, kind: Node["kind"], order: number) => {
    let n = nodes.get(id);
    if (!n) {
      n = { id, col, label, color, kind, inV: 0, outV: 0, x: 0, y: 0, h: 0, order };
      nodes.set(id, n);
    }
    return n;
  };
  const link = (s: Node, t: Node, n: number) => {
    const k = `${s.id}>${t.id}`;
    const l = links.get(k) ?? { s: s.id, t: t.id, n: 0, sy: 0, ty: 0, w: 0 };
    l.n += n;
    links.set(k, l);
    s.outV += n;
    t.inV += n;
  };
  const startRank = STEP[startAt].rank;

  for (const g of groups) {
    if (!showOpen && g.outcome === "open") continue;
    let path = g.path.map((p) => (detailed ? p : SIMPLE[p] ?? p));
    path = path.filter((p, i) => p !== path[i - 1]);
    if (startAt !== "found") {
      const i = path.findIndex((p) =>
        startAt === "interested" ? STEP[p].rank >= 1 && p !== "later" : STEP[p].rank >= startRank,
      );
      // "Starting at interested" means jobs that were in the pipeline before
      // applying: interested or recruiter-sourced.
      if (i < 0 || (startAt === "interested" && STEP[path[i]].rank !== 1)) continue;
      path = path.slice(i);
    }
    if (!path.length) continue;
    jobs += g.n;
    const ns = path.map((p) => node(p, STEP[p].rank, STEP[p].label, STEP[p].color, "step", STEP_ORDER.indexOf(p)));
    for (let i = 1; i < ns.length; i++) link(ns[i - 1], ns[i], g.n);
    const last = ns[ns.length - 1];
    const o = OUTCOME[g.outcome] ?? OUTCOME.open;
    const col = last.col + 1;
    const out = node(`${g.outcome}@${col}`, col, o.label, o.color, "outcome", 100 + OUTCOME_ORDER.indexOf(g.outcome));
    link(last, out, g.n);
  }

  // Collapse unused columns (simple mode / later starting step).
  const cols = [...new Set([...nodes.values()].map((n) => n.col))].sort((a, b) => a - b);
  const colIdx = new Map(cols.map((c, i) => [c, i]));
  const byCol: Node[][] = cols.map(() => []);
  for (const n of nodes.values()) {
    n.col = colIdx.get(n.col)!;
    byCol[n.col].push(n);
  }
  const ls = [...links.values()];
  const N = (id: string) => nodes.get(id)!;
  const span = cols.length > 1 ? (W - NODE_W - LABEL_ROOM) / (cols.length - 1) : 0;
  // Pick the largest scale at which every column fits, floors included.
  const layout = (k: number) => {
    for (const l of ls) l.w = Math.max(MIN_LINK, l.n * k);
    let tallest = 0;
    for (const c of byCol) {
      c.sort((a, b) => a.order - b.order);
      let y = 0;
      for (const n of c) {
        const inW = ls.filter((l) => l.t === n.id).reduce((a, l) => a + l.w, 0);
        const outW = ls.filter((l) => l.s === n.id).reduce((a, l) => a + l.w, 0);
        n.x = n.col * span;
        n.h = Math.max(MIN_NODE, inW, outW);
        n.y = y;
        y += n.h + PAD;
      }
      tallest = Math.max(tallest, y - PAD);
    }
    return tallest;
  };
  const sums = byCol.map((c) => c.reduce((a, n) => a + Math.max(n.inV, n.outV), 0));
  let k = Math.min(...byCol.map((c, i) => (sums[i] ? (H - PAD * (c.length - 1)) / sums[i] : Infinity)));
  if (!isFinite(k)) k = 1;
  for (let i = 0; i < 30 && layout(k) > H; i++) k *= 0.93;
  // Stack link ends on each node, ordered by the other end's position,
  // centred when the node is taller than its links (a floored node).
  for (const n of nodes.values()) {
    const outs = ls.filter((l) => l.s === n.id).sort((a, b) => N(a.t).y - N(b.t).y);
    const ins = ls.filter((l) => l.t === n.id).sort((a, b) => N(a.s).y - N(b.s).y);
    let off = (n.h - outs.reduce((a, l) => a + l.w, 0)) / 2;
    for (const l of outs) {
      l.sy = n.y + off;
      off += l.w;
    }
    off = (n.h - ins.reduce((a, l) => a + l.w, 0)) / 2;
    for (const l of ins) {
      l.ty = n.y + off;
      off += l.w;
    }
  }
  return { nodes: [...nodes.values()], links: ls, jobs, nCols: cols.length };
}

export function bandPath(x0: number, y0: number, x1: number, y1: number, w: number) {
  const xm = (x0 + x1) / 2;
  return `M${x0},${y0}C${xm},${y0} ${xm},${y1} ${x1},${y1}L${x1},${y1 + w}C${xm},${y1 + w} ${xm},${y0 + w} ${x0},${y0 + w}Z`;
}

export function PipelineSankey() {
  const [days, setDays] = useState<number>(0);
  const [source, setSource] = useState<string>("");
  const [startAt, setStartAt] = useState<StartAt>("found");
  const [detailed, setDetailed] = useState(false);
  const [showOpen, setShowOpen] = useState(true);
  const [data, setData] = useState<FlowOut | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [hover, setHover] = useState<{ text: string; x: number; y: number; id: string } | null>(null);

  useEffect(() => {
    const q = new URLSearchParams();
    if (days) q.set("days", String(days));
    if (source) q.set("source", source);
    setErr(null);
    api
      .cached<FlowOut>(`/api/v1/metrics/pipeline-flow?${q}`, 60_000)
      .then(setData)
      .catch((e) => setErr(e instanceof ApiError ? e.info.message : "Couldn't load the pipeline flow."));
  }, [days, source]);

  const g = useMemo(
    () => (data ? build(data.groups, startAt, detailed, showOpen) : null),
    [data, startAt, detailed, showOpen],
  );

  const sel = "rounded-md border border-corp-border bg-corp-surface px-2 py-1 text-xs text-corp-text";
  const nodeById = new Map(g?.nodes.map((n) => [n.id, n]) ?? []);
  const pct = (n: number) => (g && g.jobs ? `${Math.round((n / g.jobs) * 100)}%` : "");
  const move = (e: React.MouseEvent, id: string, text: string) => {
    const r = (e.currentTarget.closest("[data-sankey]") as HTMLElement).getBoundingClientRect();
    setHover({ id, text, x: e.clientX - r.left, y: e.clientY - r.top });
  };
  const lit = (l: Link) => !hover || hover.id === `${l.s}>${l.t}` || hover.id === l.s || hover.id === l.t;

  return (
    <div>
      <div className="flex flex-wrap items-center gap-2 mb-3 text-xs">
        <select className={sel} value={days} onChange={(e) => setDays(Number(e.target.value))} aria-label="Jobs added">
          <option value={0}>All time</option>
          <option value={30}>Added in the last 30 days</option>
          <option value={90}>Added in the last 90 days</option>
          <option value={180}>Added in the last 6 months</option>
          <option value={365}>Added in the last year</option>
        </select>
        <select className={sel} value={source} onChange={(e) => setSource(e.target.value)} aria-label="Source">
          <option value="">Every source</option>
          {data?.sources.map((s) => (
            <option key={s.source} value={s.source}>
              {s.source} ({s.count})
            </option>
          ))}
        </select>
        <select className={sel} value={startAt} onChange={(e) => setStartAt(e.target.value as StartAt)} aria-label="Start at">
          <option value="found">Start at: job found</option>
          <option value="interested">Start at: interested / recruiter</option>
          <option value="applied">Start at: applied</option>
        </select>
        <label className="flex items-center gap-1 text-corp-muted">
          <input type="checkbox" checked={detailed} onChange={(e) => setDetailed(e.target.checked)} />
          Every stage (responded, screening, assessment)
        </label>
        <label className="flex items-center gap-1 text-corp-muted">
          <input type="checkbox" checked={showOpen} onChange={(e) => setShowOpen(e.target.checked)} />
          Include jobs still open
        </label>
      </div>

      {err ? (
        <p className="text-sm text-corp-danger">{err}</p>
      ) : !g ? (
        <p className="text-sm text-corp-muted">Routing the paperwork…</p>
      ) : !g.jobs ? (
        <p className="text-sm text-corp-muted">No jobs match these filters.</p>
      ) : (
        <>
          <div className="relative" data-sankey onMouseLeave={() => setHover(null)}>
            <svg viewBox={`-2 -2 ${W + 4} ${H + 4}`} className="w-full h-auto" role="img"
              aria-label={`Pipeline flow of ${g.jobs} jobs`}>
              {g.links.map((l) => {
                const s = nodeById.get(l.s)!;
                const t = nodeById.get(l.t)!;
                const text = `${s.label} → ${t.label}: ${l.n} job${l.n === 1 ? "" : "s"} (${Math.round((l.n / Math.max(s.outV, 1)) * 100)}% of ${s.label})`;
                return (
                  <path
                    key={`${l.s}>${l.t}`}
                    d={bandPath(s.x + NODE_W, l.sy, t.x, l.ty, l.w)}
                    fill={t.color}
                    fillOpacity={lit(l) ? (hover ? 0.6 : 0.35) : 0.1}
                    onMouseMove={(e) => move(e, `${l.s}>${l.t}`, text)}
                  />
                );
              })}
              {g.nodes.map((n) => {
                const v = Math.max(n.inV, n.outV);
                const right = true;
                return (
                  <g key={n.id} onMouseMove={(e) => move(e, n.id, `${n.label}: ${v} job${v === 1 ? "" : "s"} (${pct(v)} of the jobs shown)`)}>
                    <rect x={n.x} y={n.y} width={NODE_W} height={n.h} rx={2} fill={n.color} />
                    {n.h >= 11 ? (
                      <text
                        x={right ? n.x + NODE_W + 5 : n.x - 5}
                        y={n.y + n.h / 2}
                        dy="0.35em"
                        textAnchor={right ? "start" : "end"}
                        className="fill-corp-text"
                        fontSize={11}
                        stroke="rgb(var(--corp-surface))"
                        strokeWidth={3}
                        paintOrder="stroke"
                      >
                        {n.label} <tspan className="fill-corp-muted">{v}</tspan>
                      </text>
                    ) : null}
                  </g>
                );
              })}
            </svg>
            {hover ? (
              <div
                className="pointer-events-none absolute z-10 rounded-md border border-corp-border bg-corp-surface2 px-2 py-1 text-xs text-corp-text shadow-lg whitespace-nowrap"
                style={{ left: hover.x + 12, top: hover.y + 12 }}
              >
                {hover.text}
              </div>
            ) : null}
          </div>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-corp-muted">
            {[
              ["Pipeline", C.blue],
              ["Recruiter reached out first", C.violet],
              ["Added later: first record is applied or beyond", C.aqua],
              ["Won", C.green],
              ["Lost", C.red],
              ["Ghosted", C.orange],
              ["Closed without applying / withdrawn", C.gray],
              ["Still open", C.grayDim],
            ].map(([label, color]) => (
              <span key={label} className="flex items-center gap-1">
                <span className="inline-block w-2.5 h-2.5 rounded-sm" style={{ background: color }} />
                {label}
              </span>
            ))}
          </div>
          <p className="text-[11px] text-corp-muted mt-1">
            {g.jobs} jobs. Each job follows every stage it ever reached, including history reconstructed from the
            activity log, then ends where it is now. Hover a band for its count.
          </p>
          <details className="mt-2">
            <summary className="text-xs text-corp-muted cursor-pointer">Show as a table</summary>
            <table className="mt-2 w-full text-xs">
              <thead>
                <tr className="text-left text-[11px] uppercase tracking-wider text-corp-muted border-b border-corp-border">
                  <th className="py-1 pr-4">From</th>
                  <th className="py-1 pr-4">To</th>
                  <th className="py-1 text-right">Jobs</th>
                </tr>
              </thead>
              <tbody>
                {[...g.links]
                  .sort((a, b) => nodeById.get(a.s)!.col - nodeById.get(b.s)!.col || b.n - a.n)
                  .map((l) => (
                    <tr key={`${l.s}>${l.t}`} className="border-b border-corp-border/50">
                      <td className="py-1 pr-4">{nodeById.get(l.s)!.label}</td>
                      <td className="py-1 pr-4">{nodeById.get(l.t)!.label}</td>
                      <td className="py-1 text-right tabular-nums">{l.n}</td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </details>
        </>
      )}
    </div>
  );
}
