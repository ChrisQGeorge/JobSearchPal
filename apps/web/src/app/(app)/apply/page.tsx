"use client";

// Auto Apply: an LLM agent (the model set for "Auto-apply" on Settings →
// Models) applies to a job in a real Chrome you watch live here — and can
// take over (CAPTCHAs, verification codes). It asks you anything it can't
// know, asks before the final submit (unless the run had auto-submit on),
// types stored logins without ever seeing them, and writes a reusable
// "skill" for every site it learns to navigate.

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { PageShell } from "@/components/PageShell";
import { api, apiUrl, ApiError } from "@/lib/api";

type Run = {
  id: number;
  job_id: number;
  job_title: string | null;
  company: string | null;
  state: "queued" | "running" | "awaiting_user" | "submitted" | "failed" | "cancelled";
  apply_url: string | null;
  instructions: string | null;
  auto_submit: boolean;
  model: string | null;
  pending_question: string | null;
  awaiting: "question" | "approval" | null;
  in_browser: boolean;
  interventions: number;
  summary: string | null;
  confirmation: string | null;
  error: string | null;
  cost_usd: number | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
};
type Step = { id: number; ts: string; kind: string; payload: Record<string, unknown> | null };
type RunDetail = Run & { steps: Step[] };
type BrowserStatus = { reachable: boolean; connected?: boolean; error?: string; tabs?: { url: string; title: string }[] };
type RunnerStatus = {
  alive: boolean;
  heartbeat_age_s: number | null;
  current_run_id: number | null;
  current_run?: Run;
  queued: number;
  last_error: string | null;
};

// One line: what the runner is doing right now, from the runner itself.
function RunnerBar({ runner, runs, onOpen }: { runner: RunnerStatus | null; runs: Run[]; onOpen: (id: number) => void }) {
  if (!runner) return null;
  const cur = runner.current_run;
  const listed = cur ? runs.find((r) => r.id === cur.id) : undefined;
  return (
    <div className="jsp-card px-3 py-2 mb-3 text-xs flex items-center gap-2 flex-wrap">
      <span className={`w-2 h-2 rounded-full ${!runner.alive ? "bg-corp-danger" : cur ? "bg-green-400 animate-pulse" : "bg-corp-muted"}`} />
      {!runner.alive ? (
        <span className="text-corp-danger">
          The auto-apply runner isn&apos;t responding{runner.heartbeat_age_s != null ? ` (last seen ${Math.round(runner.heartbeat_age_s)} s ago)` : ""} — restart the api container.
        </span>
      ) : cur ? (
        <>
          <span>
            Working on run #{cur.id}: <strong>{cur.job_title ?? `Job #${cur.job_id}`}</strong> —{" "}
            {cur.state === "awaiting_user" ? <span className="text-amber-300">waiting for you</span> : cur.state.replace("_", " ")}
          </span>
          <button className="jsp-btn-ghost text-[11px]" onClick={() => onOpen(cur.id)}>
            Open
          </button>
          {listed && listed.state !== cur.state ? (
            <span className="text-corp-danger">(list out of date — refreshing)</span>
          ) : null}
        </>
      ) : (
        <span className="text-corp-muted">Runner idle.</span>
      )}
      <span className="flex-1" />
      <span className="text-corp-muted">{runner.queued} queued</span>
      {runner.last_error ? <span className="text-corp-danger w-full">Last runner error: {runner.last_error}</span> : null}
    </div>
  );
}

type Diagnostics = {
  ok: boolean;
  checks: { name: string; ok: boolean; detail: string }[];
  recent_runs: { id: number; state: string; error: string | null; model: string | null }[];
};
type Credential = {
  id: number; domain: string; label: string; username: string | null;
  has_password: boolean; has_totp: boolean; notes: string | null; last_used_at: string | null;
};
type Skill = { id: number; domain: string; content_md: string; updated_by: string; runs_used: number; updated_at: string };
type QA = { id: number; question: string; answer: string; source: string };

const LIVE = new Set(["queued", "running", "awaiting_user"]);
const HIST_PAGE = 50; // finished runs per page
const STATE_STYLE: Record<string, string> = {
  queued: "border-corp-border text-corp-muted",
  running: "border-corp-accent/50 text-corp-accent",
  awaiting_user: "border-amber-500/50 text-amber-300",
  submitted: "border-green-500/50 text-green-300",
  failed: "border-corp-danger/50 text-corp-danger",
  cancelled: "border-corp-border text-corp-muted",
};

function when(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(/Z$|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + "Z");
  return isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function errText(e: unknown, fallback: string): string {
  return e instanceof ApiError ? e.info.message : fallback;
}

type Tab = "runs" | "logins" | "skills" | "answers";

// useSearchParams (?run=) needs a Suspense boundary for the static build.
export default function AutoApplyRoute() {
  return (
    <Suspense fallback={<PageShell title="Auto Apply"><p className="text-corp-muted">Loading…</p></PageShell>}>
      <AutoApplyPage />
    </Suspense>
  );
}

function AutoApplyPage() {
  const params = useSearchParams();
  const [tab, setTab] = useState<Tab>("runs");
  const [runs, setRuns] = useState<Run[]>([]);
  const [selected, setSelected] = useState<number | null>(Number(params.get("run")) || null);
  const [showQueue, setShowQueue] = useState(true);
  useEffect(() => {
    try {
      setShowQueue(window.localStorage.getItem("jsp:autoapply:queue") !== "0");
    } catch {
      /* storage blocked */
    }
  }, []);
  function toggleQueue() {
    setShowQueue((v) => {
      try {
        window.localStorage.setItem("jsp:autoapply:queue", v ? "0" : "1");
      } catch {
        /* storage blocked */
      }
      return !v;
    });
  }

  const [listErr, setListErr] = useState<string | null>(null);
  const [runner, setRunner] = useState<RunnerStatus | null>(null);
  // Live runs always come back in full; finished runs are paged.
  const [histPage, setHistPage] = useState(0);
  const [hasOlder, setHasOlder] = useState(false);
  const loadRuns = useCallback(async () => {
    try {
      const [all, st] = await Promise.all([
        // one extra row tells us whether an older page exists
        api.get<Run[]>(`/api/v1/autoapply/runs?limit=${HIST_PAGE + 1}&offset=${histPage * HIST_PAGE}`),
        api.get<RunnerStatus>("/api/v1/autoapply/runner").catch(() => null),
      ]);
      const done = all.filter((x) => !LIVE.has(x.state));
      setHasOlder(done.length > HIST_PAGE);
      const extra = done.length > HIST_PAGE ? done[HIST_PAGE].id : null;
      const r = extra == null ? all : all.filter((x) => x.id !== extra);
      setRuns(r);
      setRunner(st);
      setListErr(null);
      setSelected(
        (cur) =>
          cur ??
          r.find((x) => x.state === "running" || x.state === "awaiting_user")?.id ??
          r.find((x) => LIVE.has(x.state))?.id ??
          r[0]?.id ??
          null,
      );
    } catch (e) {
      // Don't silently keep showing stale states.
      setListErr(errText(e, "Couldn't refresh the runs."));
    }
  }, [histPage]);

  useEffect(() => {
    void loadRuns();
  }, [loadRuns]);

  // Keep the list fresh: every 4 s while anything is live or the runner is
  // busy, every 15 s otherwise (paused on hidden tabs).
  const anyLive = runs.some((r) => LIVE.has(r.state)) || !!runner?.current_run_id;
  useEffect(() => {
    const t = setInterval(() => {
      if (!document.hidden) void loadRuns();
    }, anyLive ? 4000 : 15000);
    return () => clearInterval(t);
  }, [anyLive, loadRuns]);
  const waiting = runs.filter((r) => r.state === "awaiting_user" && r.pending_question);
  // In progress first, then the queue in the order it will run (oldest
  // first), then finished runs newest first.
  const rank = (s: string) => (s === "running" || s === "awaiting_user" ? 0 : s === "queued" ? 1 : 2);
  const shownRuns = [...runs].sort((a, b) => {
    const d = rank(a.state) - rank(b.state);
    if (d) return d;
    return rank(a.state) === 1 ? a.id - b.id : b.id - a.id;
  });
  const queuedCount = runs.filter((r) => r.state === "queued").length;

  return (
    <PageShell
      title="Auto Apply"
      subtitle="An agent applies for you in a real browser. Watch it, answer its questions, approve the submit."
    >
      <RunnerBar runner={runner} runs={runs} onOpen={(id) => { setSelected(id); setTab("runs"); }} />
      {listErr ? <div className="jsp-card p-2 mb-3 text-xs text-corp-danger">{listErr}</div> : null}
      {waiting.length ? (
        <section className="mb-4 space-y-2">
          <h2 className="text-sm uppercase tracking-wider text-amber-300">
            Waiting for you ({waiting.length})
          </h2>
          {waiting.map((r) => (
            <QuestionCard key={`${r.id}-${r.pending_question?.length}`} run={r} showJob onDone={loadRuns} />
          ))}
        </section>
      ) : null}

      <div className={`grid gap-4 ${showQueue ? "xl:grid-cols-[minmax(0,1fr)_360px]" : ""}`}>
        <BrowserPanel queueShown={showQueue} onToggleQueue={toggleQueue} />
        {showQueue ? (
          <QueuePanel
            runs={runs}
            onQueued={(ids) => {
              void loadRuns();
              if (ids.length) setSelected(ids[0]);
              setTab("runs");
            }}
          />
        ) : null}
      </div>

      <div className="flex gap-1 mt-4 mb-3 border-b border-corp-border overflow-x-auto whitespace-nowrap">
        {(
          [
            ["runs", "Runs"],
            ["logins", "Site logins"],
            ["skills", "Site skills"],
            ["answers", "Answer bank"],
          ] as [Tab, string][]
        ).map(([k, label]) => (
          <button
            key={k}
            onClick={() => setTab(k)}
            className={`px-3 py-2 text-sm ${
              tab === k ? "text-corp-accent border-b-2 border-corp-accent" : "text-corp-muted hover:text-corp-text"
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {tab === "runs" ? (
        <div className="grid gap-4 lg:grid-cols-[280px_1fr]">
          <div className="jsp-card p-2 space-y-1 max-h-[70vh] overflow-y-auto">
            {runs.length === 0 ? (
              <p className="text-xs text-corp-muted p-2">
                No runs yet. Tick jobs in the Apply queue panel and click <strong>Auto-apply selected</strong>, or use
                the <strong>Auto-apply</strong> button on a job&apos;s page.
              </p>
            ) : null}
            {queuedCount ? (
              <p className="text-[10px] uppercase tracking-wider text-corp-muted px-2 pt-1">
                {queuedCount} queued · runs one at a time, top first
              </p>
            ) : null}
            {shownRuns.map((r) => (
              <button
                key={r.id}
                onClick={() => setSelected(r.id)}
                className={`w-full text-left rounded px-2 py-1.5 text-xs ${
                  selected === r.id ? "bg-corp-surface2" : "hover:bg-corp-surface2"
                }`}
              >
                <div className="flex items-center gap-2">
                  <span className={`px-1.5 rounded border text-[10px] ${STATE_STYLE[r.state]}`}>
                    {r.state.replace("_", " ")}
                  </span>
                  <span className="truncate flex-1">{r.job_title ?? `Job #${r.job_id}`}</span>
                </div>
                <div className="text-corp-muted truncate mt-0.5">
                  {r.company ? `${r.company} · ` : ""}
                  {when(r.created_at)}
                </div>
              </button>
            ))}
            {histPage > 0 || hasOlder ? (
              <div className="flex items-center justify-between gap-2 px-2 pt-2 border-t border-corp-border text-[11px]">
                <button
                  className="jsp-btn-ghost text-[11px] disabled:opacity-40"
                  disabled={histPage === 0}
                  onClick={() => setHistPage((p) => Math.max(0, p - 1))}
                >
                  ← Newer
                </button>
                <span className="text-corp-muted">
                  Finished {histPage * HIST_PAGE + 1}–{histPage * HIST_PAGE + shownRuns.filter((x) => !LIVE.has(x.state)).length}
                </span>
                <button
                  className="jsp-btn-ghost text-[11px] disabled:opacity-40"
                  disabled={!hasOlder}
                  onClick={() => setHistPage((p) => p + 1)}
                >
                  Older →
                </button>
              </div>
            ) : null}
          </div>
          {selected ? (
            <RunPanel key={selected} runId={selected} onChanged={loadRuns} />
          ) : (
            <div className="jsp-card p-4 text-sm text-corp-muted">Select a run.</div>
          )}
        </div>
      ) : null}
      {tab === "logins" ? <LoginsPanel /> : null}
      {tab === "skills" ? <SkillsPanel /> : null}
      {tab === "answers" ? <AnswersPanel /> : null}
    </PageShell>
  );
}

// ---- Live browser ------------------------------------------------------------

const VIEW_SIZES: [string, number][] = [["S", 420], ["M", 620], ["L", 860]];

function BrowserPanel({ queueShown, onToggleQueue }: { queueShown: boolean; onToggleQueue: () => void }) {
  const [status, setStatus] = useState<BrowserStatus | null>(null);
  // Live view height (px), remembered. Drag the bar under the view, pick a
  // preset, or go full screen. Width follows the page (hide the queue panel
  // for a wider view).
  const [height, setHeight] = useState(620);
  const [dragging, setDragging] = useState(false);
  const frameBox = useRef<HTMLDivElement>(null);
  useEffect(() => {
    try {
      const h = Number(window.localStorage.getItem("jsp:autoapply:viewHeight"));
      if (h >= 240 && h <= 2000) setHeight(h);
    } catch {
      /* storage blocked */
    }
  }, []);
  function saveHeight(h: number) {
    const clamped = Math.max(240, Math.min(2000, Math.round(h)));
    setHeight(clamped);
    try {
      window.localStorage.setItem("jsp:autoapply:viewHeight", String(clamped));
    } catch {
      /* storage blocked */
    }
  }
  function startDrag(e: React.PointerEvent) {
    e.preventDefault();
    const startY = e.clientY;
    const startH = height;
    setDragging(true); // the iframe would swallow pointer events mid-drag
    const move = (ev: PointerEvent) => setHeight(Math.max(240, Math.min(2000, startH + ev.clientY - startY)));
    const up = (ev: PointerEvent) => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      setDragging(false);
      saveHeight(startH + ev.clientY - startY);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  }
  const [show, setShow] = useState(true);
  const [control, setControl] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [diag, setDiag] = useState<Diagnostics | null>(null);
  const [checking, setChecking] = useState(false);

  async function checkSetup() {
    setChecking(true);
    try {
      setDiag(await api.get<Diagnostics>("/api/v1/autoapply/diagnostics"));
    } catch (e) {
      setMsg(errText(e, "Setup check failed."));
    } finally {
      setChecking(false);
    }
  }

  const load = useCallback(async () => {
    try {
      setStatus(await api.get<BrowserStatus>("/api/v1/autoapply/browser"));
    } catch {
      setStatus({ reachable: false, error: "Couldn't check the browser." });
    }
  }, []);
  useEffect(() => {
    void load();
    try {
      setShow(window.localStorage.getItem("jsp:autoapply:view") !== "0");
    } catch {
      /* storage blocked */
    }
  }, [load]);

  function toggleShow() {
    const next = !show;
    setShow(next);
    try {
      window.localStorage.setItem("jsp:autoapply:view", next ? "1" : "0");
    } catch {
      /* storage blocked */
    }
  }

  async function reset() {
    setMsg(null);
    try {
      await api.post("/api/v1/autoapply/browser/reset");
      setMsg("Browser reset.");
      void load();
    } catch (e) {
      setMsg(errText(e, "Reset failed."));
    }
  }

  // noVNC, served by Caddy at /browser-view/ behind the app login.
  const src =
    `/browser-view/vnc.html?autoconnect=true&reconnect=true&resize=scale&show_dot=true` +
    `&path=browser-view/websockify&view_only=${control ? "false" : "true"}`;

  return (
    <section className="jsp-card p-3 space-y-2">
      <div className="flex items-center gap-2 flex-wrap">
        <span className="text-sm font-medium">Live browser</span>
        {status ? (
          status.reachable && status.connected ? (
            <span className="text-[11px] px-1.5 py-0.5 rounded border border-green-500/40 text-green-300">
              Chrome running · {status.tabs?.length ?? 0} tab(s)
            </span>
          ) : (
            <span className="text-[11px] text-corp-danger">{status.error ?? "Chrome isn't connected yet."}</span>
          )
        ) : null}
        <span className="flex-1" />
        {show ? (
          <label className="flex items-center gap-1.5 text-xs cursor-pointer select-none">
            <input type="checkbox" checked={control} onChange={(e) => setControl(e.target.checked)} />
            Take control (mouse + keyboard)
          </label>
        ) : null}
        <button className="jsp-btn-ghost text-xs" onClick={checkSetup} disabled={checking}>
          {checking ? "Checking…" : "Check setup"}
        </button>
        <button className="jsp-btn-ghost text-xs" onClick={reset} title="Close extra tabs (only when no run is live)">
          Reset tabs
        </button>
        {show ? (
          <span className="flex items-center gap-0.5">
            {VIEW_SIZES.map(([label, h]) => (
              <button
                key={label}
                className={`jsp-btn-ghost text-[11px] px-1.5 ${Math.abs(height - h) < 30 ? "text-corp-accent" : ""}`}
                onClick={() => saveHeight(h)}
                title={`${h}px tall`}
              >
                {label}
              </button>
            ))}
            <button
              className="jsp-btn-ghost text-[11px] px-1.5"
              onClick={() => frameBox.current?.requestFullscreen?.()}
              title="Full screen (Esc to exit)"
            >
              ⛶
            </button>
          </span>
        ) : null}
        <button className="jsp-btn-ghost text-xs" onClick={onToggleQueue}>
          {queueShown ? "Hide queue" : "Show queue"}
        </button>
        <button className="jsp-btn-ghost text-xs" onClick={toggleShow}>
          {show ? "Hide view" : "Show view"}
        </button>
      </div>
      {msg ? <div className="text-xs text-corp-muted">{msg}</div> : null}
      {diag ? (
        <div className="text-xs space-y-0.5 border border-corp-border rounded p-2">
          {diag.checks.map((c) => (
            <div key={c.name} className="flex gap-2">
              <span className={c.ok ? "text-green-300" : "text-corp-danger"}>{c.ok ? "✓" : "✗"}</span>
              <span className="w-64 shrink-0">{c.name}</span>
              <span className="text-corp-muted break-all">{c.detail}</span>
            </div>
          ))}
          <button className="jsp-btn-ghost text-[11px] mt-1" onClick={() => setDiag(null)}>
            Close
          </button>
        </div>
      ) : null}
      {show ? (
        <div>
          <div ref={frameBox} className="relative w-full bg-black rounded-t overflow-hidden" style={{ height }}>
            <iframe
              key={String(control)}
              src={src}
              title="Auto-apply browser"
              className="absolute inset-0 w-full h-full border-0"
              style={{ pointerEvents: dragging ? "none" : undefined }}
            />
          </div>
          <div
            onPointerDown={startDrag}
            className="h-3 rounded-b bg-corp-surface2 hover:bg-corp-accent/30 cursor-ns-resize flex items-center justify-center select-none"
            title="Drag to resize"
          >
            <span className="block w-10 h-0.5 rounded bg-corp-muted" />
          </div>
        </div>
      ) : null}
      <p className="text-[11px] text-corp-muted">
        This Chrome keeps its own profile: you can log in to sites here yourself (turn on “Take control”) and the
        agent will reuse the session. Logins you save under <em>Site logins</em> are typed by the browser itself —
        the model never sees them.
      </p>
    </section>
  );
}

// ---- Apply queue (pick jobs to auto-apply) ------------------------------------------

type QueueItem = {
  id: number;
  title: string;
  organization_name: string | null;
  location: string | null;
  status: string;
  fit_score: number | null;
  has_resume?: boolean;
  has_cover_letter?: boolean;
};

function QueuePanel({ runs, onQueued }: { runs: Run[]; onQueued: (runIds: number[]) => void }) {
  const [items, setItems] = useState<QueueItem[] | null>(null);
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [instructions, setInstructions] = useState("");
  const [autoSubmit, setAutoSubmit] = useState(false);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [filter, setFilter] = useState("");

  const load = useCallback(async () => {
    try {
      const q = await api.get<{ items: QueueItem[] }>("/api/v1/jobs/apply-queue");
      setItems(q.items);
    } catch {
      setItems([]);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  // Latest run per job, to show what's already queued / done.
  const latestRun = new Map<number, Run>();
  for (const r of runs) if (!latestRun.has(r.job_id)) latestRun.set(r.job_id, r);
  const busyJob = (id: number) => {
    const r = latestRun.get(id);
    return !!r && LIVE.has(r.state);
  };

  const q = filter.trim().toLowerCase();
  const shown = (items ?? []).filter(
    (it) => !q || `${it.title} ${it.organization_name ?? ""}`.toLowerCase().includes(q),
  );
  const selectable = shown.filter((it) => !busyJob(it.id));

  function toggle(id: number) {
    setPicked((p) => {
      const n = new Set(p);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });
  }

  async function start() {
    setBusy(true);
    setMsg(null);
    try {
      // Keep the queue's order (in-progress first, then ready docs first).
      const ids = (items ?? []).filter((it) => picked.has(it.id)).map((it) => it.id);
      const out = await api.post<{ queued: number[]; skipped: { job_id: number; reason: string }[] }>(
        "/api/v1/autoapply/runs/bulk",
        { job_ids: ids, instructions: instructions.trim() || null, auto_submit: autoSubmit },
      );
      setPicked(new Set());
      setMsg(
        `Queued ${out.queued.length} run(s) — they go one at a time.` +
          (out.skipped.length ? ` Skipped ${out.skipped.length}: ${[...new Set(out.skipped.map((s) => s.reason))].join(" / ")}` : ""),
      );
      onQueued(out.queued);
    } catch (e) {
      setMsg(errText(e, "Couldn't queue the runs."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <aside className="jsp-card p-3 space-y-2 flex flex-col min-h-0 xl:max-h-[calc(100vh-8rem)] xl:sticky xl:top-4">
      <div className="flex items-center gap-2">
        <span className="text-sm font-medium flex-1">Apply queue</span>
        <button className="jsp-btn-ghost text-[11px]" onClick={() => void load()}>
          Refresh
        </button>
      </div>
      <p className="text-[11px] text-corp-muted">
        Jobs marked <em>Interested</em> or <em>In progress</em>. Tick the ones the agent should apply to.
      </p>
      <input
        className="jsp-input text-xs"
        placeholder="Filter by title or company"
        value={filter}
        onChange={(e) => setFilter(e.target.value)}
      />
      <div className="flex items-center gap-2 text-[11px] text-corp-muted">
        <button
          className="hover:text-corp-accent underline"
          onClick={() => setPicked(new Set(selectable.map((it) => it.id)))}
          disabled={selectable.length === 0}
        >
          Select all{q ? " shown" : ""} ({selectable.length})
        </button>
        {picked.size ? (
          <button className="hover:text-corp-accent underline" onClick={() => setPicked(new Set())}>
            Clear ({picked.size})
          </button>
        ) : null}
      </div>
      <div className="flex-1 min-h-[160px] max-h-[50vh] xl:max-h-none overflow-y-auto space-y-0.5 -mx-1">
        {items === null ? <p className="text-xs text-corp-muted px-1">Loading…</p> : null}
        {items && shown.length === 0 ? (
          <p className="text-xs text-corp-muted px-1">
            {items.length === 0 ? "Nothing in the apply queue — mark jobs Interested first." : "No matches."}
          </p>
        ) : null}
        {shown.map((it) => {
          const r = latestRun.get(it.id);
          const locked = busyJob(it.id);
          return (
            <label
              key={it.id}
              className={`flex items-start gap-2 px-1 py-1 rounded text-xs ${locked ? "opacity-60" : "hover:bg-corp-surface2 cursor-pointer"}`}
            >
              <input
                type="checkbox"
                className="mt-0.5"
                disabled={locked}
                checked={picked.has(it.id)}
                onChange={() => toggle(it.id)}
              />
              <span className="min-w-0 flex-1">
                <span className="block truncate">
                  <Link href={`/jobs/${it.id}`} className="hover:text-corp-accent" onClick={(e) => e.stopPropagation()}>
                    {it.title}
                  </Link>
                </span>
                <span className="block truncate text-corp-muted">
                  {it.organization_name ?? "—"}
                  {it.fit_score != null ? ` · fit ${it.fit_score}` : ""}
                  {it.status === "in_progress" ? " · in progress" : ""}
                </span>
                <span className="flex gap-1 mt-0.5 flex-wrap">
                  {it.has_resume === false ? (
                    <span className="text-[10px] px-1 rounded border border-amber-500/40 text-amber-300" title="No tailored resume — the agent has nothing to upload">
                      no resume
                    </span>
                  ) : null}
                  {r ? (
                    <span className={`text-[10px] px-1 rounded border ${STATE_STYLE[r.state]}`}>
                      auto-apply: {r.state.replace("_", " ")}
                    </span>
                  ) : null}
                </span>
              </span>
            </label>
          );
        })}
      </div>
      <textarea
        className="jsp-input text-xs min-h-[48px]"
        placeholder="Instructions for these runs (optional)"
        value={instructions}
        onChange={(e) => setInstructions(e.target.value)}
      />
      <label className="flex items-start gap-2 text-[11px]">
        <input type="checkbox" className="mt-0.5" checked={autoSubmit} onChange={(e) => setAutoSubmit(e.target.checked)} />
        <span>
          Submit without asking me
          <span className="block text-corp-muted">Off: each run stops for your approval before the final submit.</span>
        </span>
      </label>
      <button className="jsp-btn-primary text-sm" disabled={busy || picked.size === 0} onClick={start}>
        {busy ? "Queuing…" : `Auto-apply selected (${picked.size})`}
      </button>
      {msg ? <div className="text-[11px] text-corp-muted">{msg}</div> : null}
    </aside>
  );
}

// A pending question / submit approval from one run — used in the run view
// and in the "Waiting for you" list at the top of the page.
function QuestionCard({ run, onDone, showJob = false }: { run: Run; onDone: () => void | Promise<void>; showJob?: boolean }) {
  const [answer, setAnswer] = useState("");
  const [note, setNote] = useState("");
  const [remember, setRemember] = useState(true);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);

  async function act(path: string, body?: unknown) {
    setBusy(true);
    setMsg(null);
    try {
      await api.post(`/api/v1/autoapply/runs/${run.id}/${path}`, body);
      setAnswer("");
      setNote("");
      await onDone();
    } catch (e) {
      setMsg(errText(e, "Request failed."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="jsp-card p-3 border-l-4 border-l-amber-500 space-y-2">
      {showJob ? (
        <div className="text-xs text-corp-muted">
          Run #{run.id} ·{" "}
          <Link href={`/jobs/${run.job_id}`} className="hover:text-corp-accent">
            {run.job_title ?? `Job #${run.job_id}`}
          </Link>
          {run.company ? ` · ${run.company}` : ""}
        </div>
      ) : null}
      <div className="text-sm font-medium text-amber-300">
        {run.awaiting === "approval"
          ? "The agent is ready to submit"
          : run.in_browser
            ? "The agent is stuck — step in on the browser"
            : "The agent needs you"}
      </div>
      <div className="text-sm whitespace-pre-wrap">{run.pending_question}</div>
      {run.awaiting === "approval" ? (
        <>
          <textarea
            className="jsp-input text-sm min-h-[60px]"
            placeholder="Optional note — e.g. what to change before submitting"
            value={note}
            onChange={(e) => setNote(e.target.value)}
          />
          <div className="flex gap-2">
            <button className="jsp-btn-primary text-sm" disabled={busy} onClick={() => act("approve", { approved: true, note })}>
              Approve & submit
            </button>
            <button className="jsp-btn-ghost text-sm" disabled={busy} onClick={() => act("approve", { approved: false, note })}>
              Don&apos;t submit
            </button>
          </div>
          <p className="text-[11px] text-corp-muted">Check the filled form in the live view above before approving.</p>
        </>
      ) : (
        <>
          {run.in_browser ? (
            <p className="text-xs text-corp-muted">
              Turn on <strong>Take control</strong> in the live view above and get past it yourself. Your clicks,
              choices and page changes are recorded (never what you type). Then say below what the problem was
              and what you did — the agent continues from there, and this site gets a skill so it goes smoothly
              next time.
            </p>
          ) : null}
          <textarea
            className="jsp-input text-sm min-h-[60px]"
            placeholder={
              run.in_browser
                ? "What was wrong and what you did — e.g. “a cookie banner covered the button; I accepted it and used Apply Manually”"
                : "Your answer"
            }
            value={answer}
            onChange={(e) => setAnswer(e.target.value)}
          />
          <div className="flex items-center gap-3">
            <button
              className="jsp-btn-primary text-sm"
              disabled={busy || !answer.trim()}
              onClick={() => act("answer", { answer, remember: remember && !run.in_browser })}
            >
              Send
            </button>
            {!run.in_browser ? (
              <label className="flex items-center gap-1.5 text-xs">
                <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} />
                Remember this answer for future applications
              </label>
            ) : null}
          </div>
        </>
      )}
      {msg ? <div className="text-xs text-corp-danger">{msg}</div> : null}
    </section>
  );
}

// ---- One run -------------------------------------------------------------------

function stepLine(s: Step): { tone: string; text: string } {
  const p = s.payload ?? {};
  const tool = String(p.tool ?? "").replace(/^mcp__(browser|jsp)__/, "");
  switch (s.kind) {
    case "tool": {
      const input = p.input as Record<string, unknown> | undefined;
      const hint = input
        ? String(input.url ?? input.element ?? input.text ?? input.paths ?? "").slice(0, 140)
        : "";
      return { tone: "text-corp-muted", text: `→ ${tool}${hint ? `  ${hint}` : ""}` };
    }
    case "note":
      return { tone: "", text: String(p.text ?? "") };
    case "progress":
      return { tone: "text-corp-accent", text: String(p.text ?? "") };
    case "ask_user":
      return { tone: "text-amber-300", text: `Asked you: ${String(p.question ?? "")}` };
    case "answer":
      return { tone: "text-green-300", text: `You: ${String(p.answer ?? "")}` };
    case "intervention": {
      const acts = (p.actions as string[] | undefined) ?? [];
      return {
        tone: "text-green-300",
        text:
          `You stepped in on ${String(p.domain ?? "the site")}` +
          (acts.length ? `:\n  · ${acts.join("\n  · ")}` : " (no browser actions recorded)"),
      };
    }
    case "error":
      return { tone: "text-corp-danger", text: String(p.text ?? "") };
    case "finish":
      return { tone: "text-green-300", text: `Finished: ${String(p.status)} — ${String(p.summary ?? "")}` };
    default:
      return { tone: "", text: JSON.stringify(p) };
  }
}

function RunPanel({ runId, onChanged }: { runId: number; onChanged: () => void }) {
  const [run, setRun] = useState<Run | null>(null);
  const [steps, setSteps] = useState<Step[]>([]);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const lastStep = useRef(0);
  const logRef = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    try {
      const d = await api.get<RunDetail>(`/api/v1/autoapply/runs/${runId}?after_step=${lastStep.current}`);
      const { steps: newSteps, ...rest } = d;
      setRun(rest);
      if (newSteps.length) {
        lastStep.current = newSteps[newSteps.length - 1].id;
        setSteps((prev) => [...prev, ...newSteps]);
      }
    } catch {
      /* next tick */
    }
  }, [runId]);

  useEffect(() => {
    void load();
  }, [load]);
  const live = run ? LIVE.has(run.state) : false;
  useEffect(() => {
    if (!live) return;
    const t = setInterval(() => {
      if (!document.hidden) void load();
    }, 2000);
    return () => clearInterval(t);
  }, [live, load]);
  useEffect(() => {
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [steps.length]);

  async function act(path: string, body?: unknown) {
    setBusy(true);
    setMsg(null);
    try {
      await api.post(`/api/v1/autoapply/runs/${runId}/${path}`, body);
      await load();
      onChanged();
    } catch (e) {
      setMsg(errText(e, "Request failed."));
    } finally {
      setBusy(false);
    }
  }

  if (!run) return <div className="jsp-card p-4 text-sm text-corp-muted">Loading run…</div>;

  return (
    <div className="space-y-3 min-w-0">
      <section className="jsp-card p-3 space-y-1.5">
        <div className="flex items-center gap-2 flex-wrap">
          <span className={`text-[11px] px-1.5 py-0.5 rounded border ${STATE_STYLE[run.state]}`}>
            {run.state.replace("_", " ")}
          </span>
          <Link href={`/jobs/${run.job_id}`} className="text-sm font-medium hover:text-corp-accent">
            {run.job_title ?? `Job #${run.job_id}`}
          </Link>
          <span className="flex-1" />
          <a
            className="jsp-btn-ghost text-xs"
            href={apiUrl(`/api/v1/autoapply/runs/${runId}/log`)}
            title="Full diagnostic log for this run (tool calls, results, errors) — send it when something goes wrong"
          >
            Download log
          </a>
          {live ? (
            <button className="jsp-btn-ghost text-xs text-corp-danger border-corp-danger/40" disabled={busy} onClick={() => act("cancel")}>
              Cancel run
            </button>
          ) : null}
        </div>
        <div className="text-[11px] text-corp-muted break-all">
          {run.apply_url} · model {run.model ?? "default"} · {run.auto_submit ? "auto-submit ON" : "asks before submitting"}
          {run.cost_usd != null ? ` · $${run.cost_usd.toFixed(2)}` : ""}
        </div>
        {run.instructions ? <div className="text-xs">Your instructions: {run.instructions}</div> : null}
        {run.state === "queued" ? (
          <div className="text-xs text-corp-muted">Waiting for the browser — runs go one at a time.</div>
        ) : null}
        {run.confirmation ? <div className="text-xs text-green-300">Confirmation: {run.confirmation}</div> : null}
        {run.summary ? <div className="text-xs whitespace-pre-wrap">{run.summary}</div> : null}
        {run.error && run.state !== "submitted" ? (
          <div className="text-xs text-corp-danger whitespace-pre-wrap">{run.error}</div>
        ) : null}
      </section>

      {run.state === "awaiting_user" && run.pending_question ? (
        <QuestionCard
          run={run}
          onDone={async () => {
            await load();
            onChanged();
          }}
        />
      ) : null}
      {msg ? <div className="text-xs text-corp-danger">{msg}</div> : null}

      <section className="jsp-card p-3">
        <div className="text-xs uppercase tracking-wider text-corp-muted mb-2">What the agent did</div>
        <div ref={logRef} className="max-h-[50vh] overflow-y-auto space-y-1 text-xs font-mono">
          {steps.length === 0 ? <div className="text-corp-muted">Nothing yet.</div> : null}
          {steps.map((s) => {
            const { tone, text } = stepLine(s);
            return (
              <div key={s.id} className={`whitespace-pre-wrap break-words ${tone}`}>
                <span className="text-corp-muted mr-2">{new Date(s.ts.endsWith("Z") ? s.ts : s.ts + "Z").toLocaleTimeString()}</span>
                {text}
              </div>
            );
          })}
        </div>
      </section>
    </div>
  );
}

// ---- Site logins -----------------------------------------------------------------

const EMPTY_CRED = { domain: "", label: "", username: "", password: "", totp_secret: "", notes: "" };

function LoginsPanel() {
  const [rows, setRows] = useState<Credential[]>([]);
  const [form, setForm] = useState(EMPTY_CRED);
  const [editing, setEditing] = useState<number | null>(null);
  const [msg, setMsg] = useState<string | null>(null);

  const load = useCallback(async () => {
    setRows(await api.get<Credential[]>("/api/v1/autoapply/credentials").catch(() => []));
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  async function save() {
    setMsg(null);
    try {
      if (editing) await api.put(`/api/v1/autoapply/credentials/${editing}`, form);
      else await api.post("/api/v1/autoapply/credentials", form);
      setForm(EMPTY_CRED);
      setEditing(null);
      await load();
      setMsg("Saved. The password / authenticator secret is stored encrypted and never shown again.");
    } catch (e) {
      setMsg(errText(e, "Save failed."));
    }
  }

  async function remove(id: number) {
    if (!confirm("Delete this login?")) return;
    await api.delete(`/api/v1/autoapply/credentials/${id}`);
    await load();
  }

  return (
    <div className="space-y-3">
      <SignupCard onSaved={load} />
      <section className="jsp-card p-4 space-y-3">
        <h3 className="text-sm uppercase tracking-wider text-corp-muted">{editing ? "Edit login" : "Add a login"}</h3>
        <p className="text-xs text-corp-muted">
          The agent sees only the site, label and username. When it needs the password (or a 2FA code from an
          authenticator secret) the browser types it straight into the focused field — and only on the login&apos;s own
          domain. Use a registrable domain (<span className="font-mono">linkedin.com</span>,{" "}
          <span className="font-mono">myworkdayjobs.com</span>) or one tenant (
          <span className="font-mono">acme.wd5.myworkdayjobs.com</span>).
        </p>
        <div className="grid gap-2 md:grid-cols-2">
          {(
            [
              ["domain", "Site domain", "linkedin.com", "text"],
              ["label", "Label", "LinkedIn — personal", "text"],
              ["username", "Username / email", "", "text"],
              ["password", editing ? "New password (blank = keep)" : "Password", "", "password"],
              ["totp_secret", editing ? "New authenticator secret (blank = keep)" : "Authenticator secret (optional, base32)", "", "password"],
              ["notes", "Notes for the agent (optional)", "e.g. use 'Sign in with email', not Google", "text"],
            ] as [keyof typeof EMPTY_CRED, string, string, string][]
          ).map(([k, label, ph, type]) => (
            <label key={k} className="text-xs text-corp-muted">
              {label}
              <input
                className="jsp-input text-sm mt-1"
                type={type}
                autoComplete="off"
                placeholder={ph}
                value={form[k]}
                onChange={(e) => setForm((f) => ({ ...f, [k]: e.target.value }))}
              />
            </label>
          ))}
        </div>
        <div className="flex gap-2">
          <button className="jsp-btn-primary text-sm" disabled={!form.domain.trim() || !form.label.trim()} onClick={save}>
            {editing ? "Save changes" : "Add login"}
          </button>
          {editing ? (
            <button className="jsp-btn-ghost text-sm" onClick={() => { setEditing(null); setForm(EMPTY_CRED); }}>
              Cancel
            </button>
          ) : null}
        </div>
        {msg ? <div className="text-xs">{msg}</div> : null}
      </section>
      <section className="jsp-card p-2">
        {rows.length === 0 ? <p className="text-xs text-corp-muted p-2">No logins stored.</p> : null}
        {rows.map((c) => (
          <div key={c.id} className="flex items-center gap-3 px-2 py-1.5 text-sm border-b border-corp-border last:border-0">
            <span className="font-mono text-xs w-56 truncate">{c.domain}</span>
            <span className="flex-1 truncate">
              {c.label}
              {c.username ? <span className="text-corp-muted"> · {c.username}</span> : null}
            </span>
            <span className="text-[11px] text-corp-muted">
              {c.has_password ? "password" : "no password"}
              {c.has_totp ? " · 2FA" : ""}
              {c.last_used_at ? ` · used ${when(c.last_used_at)}` : ""}
            </span>
            <button
              className="jsp-btn-ghost text-xs"
              onClick={() => {
                setEditing(c.id);
                setForm({ domain: c.domain, label: c.label, username: c.username ?? "", password: "", totp_secret: "", notes: c.notes ?? "" });
              }}
            >
              Edit
            </button>
            <button className="jsp-btn-ghost text-xs text-corp-danger border-corp-danger/40" onClick={() => remove(c.id)}>
              Delete
            </button>
          </div>
        ))}
      </section>
    </div>
  );
}

// The email + password the agent uses to create accounts on sites with no
// stored login (a company's own Workday site wants a new one every time).
function SignupCard({ onSaved }: { onSaved: () => void }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [hasPassword, setHasPassword] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);

  useEffect(() => {
    api
      .get<{ email: string | null; has_password: boolean }>("/api/v1/autoapply/signup")
      .then((s) => {
        setEmail(s.email ?? "");
        setHasPassword(s.has_password);
      })
      .catch(() => {});
  }, []);

  async function save() {
    setMsg(null);
    try {
      const s = await api.put<{ email: string; has_password: boolean }>("/api/v1/autoapply/signup", {
        email,
        password: password || null,
      });
      setHasPassword(s.has_password);
      setPassword("");
      setMsg("Saved.");
      onSaved();
    } catch (e) {
      setMsg(errText(e, "Save failed."));
    }
  }

  return (
    <section className="jsp-card p-4 space-y-3 border-l-4 border-l-corp-accent">
      <h3 className="text-sm uppercase tracking-wider text-corp-muted">Standard sign-up account</h3>
      <p className="text-xs text-corp-muted">
        When a site needs an account and there&apos;s no login stored for it — e.g. a company&apos;s own Workday career
        site, which asks you to register every time — the agent creates one with this email and password, then
        saves it as a login for that exact site so the next visit signs in. Use a strong password that meets
        typical rules (upper/lower case, a number, a symbol). Email verification still needs you.
      </p>
      <div className="grid gap-2 md:grid-cols-[1fr_1fr_auto] items-end">
        <label className="text-xs text-corp-muted">
          Email for new accounts
          <input className="jsp-input text-sm mt-1" value={email} onChange={(e) => setEmail(e.target.value)} />
        </label>
        <label className="text-xs text-corp-muted">
          {hasPassword ? "New password (blank = keep)" : "Password for new accounts"}
          <input
            className="jsp-input text-sm mt-1"
            type="password"
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </label>
        <button
          className="jsp-btn-primary text-sm"
          disabled={!email.trim() || (!hasPassword && !password)}
          onClick={save}
        >
          Save
        </button>
      </div>
      {msg ? <div className="text-xs">{msg}</div> : null}
    </section>
  );
}

// ---- Site skills -------------------------------------------------------------------

function SkillsPanel() {
  const [rows, setRows] = useState<Skill[]>([]);
  const [open, setOpen] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [newDomain, setNewDomain] = useState("");
  const [msg, setMsg] = useState<string | null>(null);

  const load = useCallback(async () => {
    setRows(await api.get<Skill[]>("/api/v1/autoapply/skills").catch(() => []));
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  async function save(domain: string) {
    setMsg(null);
    try {
      await api.put(`/api/v1/autoapply/skills/${encodeURIComponent(domain)}`, { content_md: draft });
      setOpen(null);
      setNewDomain("");
      await load();
    } catch (e) {
      setMsg(errText(e, "Save failed."));
    }
  }

  return (
    <div className="space-y-3">
      <p className="text-xs text-corp-muted">
        Playbooks for sites that gave the agent trouble. A skill is only written when the agent got stuck and you
        stepped in: it&apos;s built from what you said the problem was and what you did in the browser, and the agent
        reads it the next time it&apos;s on that site. Edit them to steer it.
      </p>
      <section className="jsp-card p-3 flex gap-2 items-end flex-wrap">
        <label className="text-xs text-corp-muted">
          New skill for site
          <input className="jsp-input text-sm mt-1 font-mono" placeholder="greenhouse.io" value={newDomain} onChange={(e) => setNewDomain(e.target.value)} />
        </label>
        <button
          className="jsp-btn-ghost text-sm"
          disabled={!newDomain.trim()}
          onClick={() => {
            setOpen(newDomain.trim());
            setDraft("");
          }}
        >
          Write one
        </button>
      </section>
      {open && !rows.some((r) => r.domain === open) ? (
        <SkillEditor domain={open} draft={draft} setDraft={setDraft} onSave={() => save(open)} onCancel={() => setOpen(null)} />
      ) : null}
      {msg ? <div className="text-xs text-corp-danger">{msg}</div> : null}
      {rows.length === 0 ? (
        <p className="text-xs text-corp-muted">No skills yet — they appear after you help the agent past a tricky site.</p>
      ) : null}
      {rows.map((s) => (
        <section key={s.id} className="jsp-card p-3 space-y-2">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="font-mono text-sm">{s.domain}</span>
            <span className="text-[11px] text-corp-muted">
              by {s.updated_by} · used in {s.runs_used} run(s) · {when(s.updated_at)}
            </span>
            <span className="flex-1" />
            <button
              className="jsp-btn-ghost text-xs"
              onClick={() => {
                setOpen(s.domain);
                setDraft(s.content_md);
              }}
            >
              Edit
            </button>
            <button
              className="jsp-btn-ghost text-xs text-corp-danger border-corp-danger/40"
              onClick={async () => {
                if (!confirm(`Delete the skill for ${s.domain}?`)) return;
                await api.delete(`/api/v1/autoapply/skills/${s.id}`);
                await load();
              }}
            >
              Delete
            </button>
          </div>
          {open === s.domain ? (
            <SkillEditor domain={s.domain} draft={draft} setDraft={setDraft} onSave={() => save(s.domain)} onCancel={() => setOpen(null)} />
          ) : (
            <pre className="text-xs whitespace-pre-wrap text-corp-text">{s.content_md}</pre>
          )}
        </section>
      ))}
    </div>
  );
}

function SkillEditor(props: {
  domain: string;
  draft: string;
  setDraft: (v: string) => void;
  onSave: () => void;
  onCancel: () => void;
}) {
  return (
    <div className="space-y-2">
      <textarea
        className="jsp-input text-xs font-mono min-h-[220px]"
        value={props.draft}
        onChange={(e) => props.setDraft(e.target.value)}
        placeholder={`How to apply on ${props.domain}: where the form is, how login works, tricky fields…`}
      />
      <div className="flex gap-2">
        <button className="jsp-btn-primary text-sm" disabled={!props.draft.trim()} onClick={props.onSave}>
          Save skill
        </button>
        <button className="jsp-btn-ghost text-sm" onClick={props.onCancel}>
          Cancel
        </button>
      </div>
    </div>
  );
}

// ---- Answer bank -------------------------------------------------------------------

function AnswersPanel() {
  const [rows, setRows] = useState<QA[]>([]);
  const [q, setQ] = useState("");
  const [a, setA] = useState("");
  const [msg, setMsg] = useState<string | null>(null);

  const load = useCallback(async () => {
    setRows(await api.get<QA[]>("/api/v1/autoapply/answers").catch(() => []));
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  async function add() {
    setMsg(null);
    try {
      await api.post("/api/v1/autoapply/answers", { question: q, answer: a });
      setQ("");
      setA("");
      await load();
    } catch (e) {
      setMsg(errText(e, "Save failed."));
    }
  }

  return (
    <div className="space-y-3">
      <p className="text-xs text-corp-muted">
        Answers the agent reuses on application forms (“Are you willing to relocate?”, “Notice period?”). Answers you
        give during a run land here when “Remember” is ticked.
      </p>
      <section className="jsp-card p-3 grid gap-2 md:grid-cols-[1fr_1fr_auto] items-end">
        <label className="text-xs text-corp-muted">
          Question
          <input className="jsp-input text-sm mt-1" value={q} onChange={(e) => setQ(e.target.value)} />
        </label>
        <label className="text-xs text-corp-muted">
          Answer
          <input className="jsp-input text-sm mt-1" value={a} onChange={(e) => setA(e.target.value)} />
        </label>
        <button className="jsp-btn-primary text-sm" disabled={!q.trim() || !a.trim()} onClick={add}>
          Add
        </button>
      </section>
      {msg ? <div className="text-xs text-corp-danger">{msg}</div> : null}
      <section className="jsp-card p-2">
        {rows.length === 0 ? <p className="text-xs text-corp-muted p-2">No saved answers yet.</p> : null}
        {rows.map((r) => (
          <div key={r.id} className="flex items-start gap-3 px-2 py-1.5 text-sm border-b border-corp-border last:border-0">
            <div className="flex-1 min-w-0">
              <div className="truncate">{r.question}</div>
              <div className="text-xs text-corp-muted whitespace-pre-wrap">{r.answer}</div>
            </div>
            <span className="text-[11px] text-corp-muted">{r.source}</span>
            <button
              className="jsp-btn-ghost text-xs text-corp-danger border-corp-danger/40"
              onClick={async () => {
                await api.delete(`/api/v1/autoapply/answers/${r.id}`);
                await load();
              }}
            >
              Delete
            </button>
          </div>
        ))}
      </section>
    </div>
  );
}
