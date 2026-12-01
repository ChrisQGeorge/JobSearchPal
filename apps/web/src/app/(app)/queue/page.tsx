"use client";

import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";
import { PageShell } from "@/components/PageShell";
import { Paginator, type PageSize } from "@/components/Paginator";
import { api, apiUrl, ApiError } from "@/lib/api";
import {
  JOB_STATUSES,
  type JobFetchQueueItem,
  type JobFetchQueueState,
  type JobStatus,
} from "@/lib/types";

type Filter = "active" | "waiting" | "done" | "error" | "all";

// Unified activity row — includes both persistent fetch-queue items and
// in-memory Companion task rows. See ActivityRowOut in jobs.py.
type ActivityRow = {
  id: string;                 // "fetch:<id>" or "task:<source>:<item_id>"
  kind: "fetch" | "companion";
  source: string;
  label: string;
  status: string;             // queued | processing | running | done | error
  started_at: string | null;
  updated_at: string | null;
  finished_at: string | null;
  last_text: string | null;
  last_tool: string | null;
  error: string | null;
  // fetch-specific
  fetch_queue_id: number | null;
  url: string | null;
  attempts: number | null;
  resume_after: string | null;
  tracked_job_id: number | null;
  // companion-specific
  cost_usd: number | null;
  duration_ms: number | null;
  num_turns: number | null;
};

// Envelope from GET /jobs/activity. `rows` is capped server-side (~200);
// `counts` covers the user's entire fetch-queue table so the KPI tiles
// stay accurate past the cap. Companion bus rows are all in `rows`.
type ActivityFeed = {
  rows: ActivityRow[];
  filtered_total?: number;
  page?: number;
  page_size?: number;
  live_counts?: Record<string, number>;
  counts: Record<string, number>;
  total: number;
  next_resume_at: string | null;
};

const STATUS_STYLES: Record<string, string> = {
  queued: "bg-corp-surface2 text-corp-muted border-corp-border",
  running: "bg-sky-500/25 text-sky-300 border-sky-500/40 animate-pulse",
  processing: "bg-sky-500/25 text-sky-300 border-sky-500/40 animate-pulse",
  done: "bg-emerald-500/25 text-emerald-300 border-emerald-500/40",
  error: "bg-corp-danger/20 text-corp-danger border-corp-danger/40",
  // `stale` is the bus's lazy-sweep transition — a task that sat in
  // `running` past the timeout without a terminal event. Treat it
  // like `error` for color so the user notices.
  stale: "bg-corp-accent2/20 text-corp-accent2 border-corp-accent2/40",
  // `cancelled` is a user-initiated stop from this page's Cancel button.
  cancelled: "bg-corp-surface2 text-corp-muted border-corp-border",
};

const WAITING_STYLE =
  "bg-corp-accent2/20 text-corp-accent2 border-corp-accent2/40";

function isWaiting(it: ActivityRow): boolean {
  return !!it.resume_after && new Date(it.resume_after) > new Date();
}

function isActive(it: ActivityRow): boolean {
  return (
    !isWaiting(it) &&
    (it.status === "queued" ||
      it.status === "processing" ||
      it.status === "running")
  );
}

export default function QueuePage() {
  const [items, setItems] = useState<ActivityRow[]>([]);
  const [dbCounts, setDbCounts] = useState<Record<string, number>>({});
  const [serverNextResume, setServerNextResume] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState<string | null>(null);
  const [filter, setFilter] = useState<Filter>("active");
  const [url, setUrl] = useState("");
  const [desiredStatus, setDesiredStatus] = useState<JobStatus | "">("");
  const [desiredApplied, setDesiredApplied] = useState("");
  const [desiredPosted, setDesiredPosted] = useState("");
  const [adding, setAdding] = useState(false);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const taskStreamRef = useRef<EventSource | null>(null);
  // Server-side filtering + paging (the list used to be the newest 200
  // rows filtered in the browser, so older done/errored rows never showed).
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState<PageSize>(30);
  const [sourceFilter, setSourceFilter] = useState("");
  const [qInput, setQInput] = useState("");
  const [q, setQ] = useState("");
  const [filteredTotal, setFilteredTotal] = useState(0);
  const [liveCounts, setLiveCounts] = useState<Record<string, number>>({});
  // Latest query for the poll timer / SSE handler (avoid stale closures).
  const queryRef = useRef({ filter, page, pageSize, sourceFilter, q });
  queryRef.current = { filter, page, pageSize, sourceFilter, q };

  useEffect(() => {
    const t = setTimeout(() => setQ(qInput.trim()), 300);
    return () => clearTimeout(t);
  }, [qInput]);

  async function refresh() {
    const cur = queryRef.current;
    const size = cur.pageSize === "all" ? 500 : cur.pageSize;
    const params = new URLSearchParams({
      state: cur.filter,
      page: String(cur.pageSize === "all" ? 0 : cur.page),
      page_size: String(size),
    });
    if (cur.sourceFilter) params.set("source", cur.sourceFilter);
    if (cur.q) params.set("q", cur.q);
    try {
      const data = await api.get<ActivityFeed>(`/api/v1/jobs/activity?${params}`);
      // Backend already sorts most-recent-first.
      setItems(data.rows);
      setDbCounts(data.counts);
      setLiveCounts(data.live_counts ?? {});
      setFilteredTotal(data.filtered_total ?? data.rows.length);
      setServerNextResume(data.next_resume_at);
      setErr(null);
    } catch (e) {
      setErr(e instanceof ApiError ? `HTTP ${e.status}` : "Load failed.");
    } finally {
      setLoading(false);
    }
  }

  // New filter → back to page 1.
  useEffect(() => {
    setPage(0);
  }, [filter, sourceFilter, q, pageSize]);

  useEffect(() => {
    void refresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filter, page, pageSize, sourceFilter, q]);

  // Live task-row updates from the server. Merges in-place by id so we
  // don't need a full refresh between polls.
  useEffect(() => {
    const es = new EventSource(apiUrl("/api/v1/jobs/activity/stream"));
    taskStreamRef.current = es;
    es.onmessage = (evt) => {
      try {
        const raw = JSON.parse(evt.data);
        if (raw.kind !== "task_update") return;
        const row: ActivityRow = {
          id: `task:${raw.key}`,
          kind: "companion",
          source: raw.source,
          label: raw.label || raw.source,
          status: raw.status || "running",
          started_at: raw.started_at ?? null,
          updated_at: raw.updated_at ?? null,
          finished_at: raw.finished_at ?? null,
          last_text: raw.last_text ?? null,
          last_tool: raw.last_tool ?? null,
          error: raw.error ?? null,
          fetch_queue_id: null,
          url: null,
          attempts: null,
          resume_after: null,
          tracked_job_id: null,
          cost_usd: raw.cost_usd ?? null,
          duration_ms: raw.duration_ms ?? null,
          num_turns: raw.num_turns ?? null,
        };
        setItems((prev) => {
          const cur = queryRef.current;
          const present = prev.some((p) => p.id === row.id);
          // A row not on this page is only added on page 1 of a view it
          // belongs to; everything else waits for the next poll.
          const fits =
            cur.page === 0 &&
            !cur.sourceFilter &&
            !cur.q &&
            (cur.filter === "all" || (cur.filter === "active" && row.status === "running"));
          if (!present && !fits) return prev;
          const without = prev.filter((p) => p.id !== row.id);
          const next = [row, ...without];
          next.sort((a, b) => {
            const ta = a.updated_at ? new Date(a.updated_at).getTime() : 0;
            const tb = b.updated_at ? new Date(b.updated_at).getTime() : 0;
            return tb - ta;
          });
          const size = cur.pageSize === "all" ? 500 : cur.pageSize;
          return next.slice(0, size);
        });
      } catch {
        /* non-fatal */
      }
    };
    es.onerror = () => {
      /* auto-reconnect from EventSource; nothing to do */
    };
    return () => {
      es.close();
      taskStreamRef.current = null;
    };
  }, []);

  // Adaptive poll schedule. Fast (3s) ONLY while something is actually
  // executing — a deep queued backlog drains one task at a time, so its
  // rows change on the minutes scale, and every poll costs the server a
  // full queue sweep. Merely-queued/waiting → 15s; idle → 30s. The SSE
  // stream covers live progress of the running task in between.
  const hasProcessing = items.some(
    (i) => i.status === "processing" || i.status === "running",
  );
  const hasPending =
    (dbCounts["queued"] ?? 0) > 0 || items.some((i) => i.status === "queued");
  useEffect(() => {
    if (pollRef.current) clearInterval(pollRef.current);
    const ms = hasProcessing ? 3000 : hasPending ? 15000 : 30000;
    // Hidden tab: skip ticks (the live stream still delivers progress).
    pollRef.current = setInterval(() => {
      if (!document.hidden) refresh();
    }, ms);
    return () => {
      if (pollRef.current) clearInterval(pollRef.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasProcessing, hasPending]);

  async function enqueue(e: React.FormEvent) {
    e.preventDefault();
    const u = url.trim();
    if (!u) return;
    setAdding(true);
    setErr(null);
    try {
      await api.post<JobFetchQueueItem>("/api/v1/jobs/queue", {
        url: u,
        desired_status: desiredStatus || null,
        desired_date_applied: desiredApplied || null,
        desired_date_posted: desiredPosted || null,
      });
      setUrl("");
      await refresh();
    } catch (e) {
      setErr(
        e instanceof ApiError ? `Enqueue failed (HTTP ${e.status}).` : "Enqueue failed.",
      );
    } finally {
      setAdding(false);
    }
  }

  async function retry(fetchQueueId: number) {
    await api.post(`/api/v1/jobs/queue/${fetchQueueId}/retry`);
    await refresh();
  }

  async function retryAllFailed() {
    try {
      const res = await api.post<{ retried: number }>(
        "/api/v1/jobs/queue/retry-failed",
      );
      // No toast/banner library here; just refresh so the affected rows
      // visibly move from error → queued. The button's count label will
      // drop to zero on the next refresh tick.
      await refresh();
      // Surface a quick console line in case the user wants to confirm.
      // eslint-disable-next-line no-console
      console.info(`Retry-failed: ${res.retried} row(s) re-queued.`);
    } catch (e) {
      setErr(e instanceof ApiError ? `HTTP ${e.status}` : "Retry-all failed.");
    }
  }

  async function remove(fetchQueueId: number) {
    // Look up the row so we can give the user a state-aware confirm.
    // Cancelling something mid-flight has a different cost (Claude
    // subprocess keeps burning budget until it finishes naturally)
    // than removing a long-finished row, so don't lump them together.
    const it = items.find((i) => i.fetch_queue_id === fetchQueueId);
    const isInFlight =
      it != null &&
      (it.status === "running" ||
        it.status === "processing" ||
        it.status === "queued");
    const prompt = isInFlight
      ? "Cancel this task? The row will be dropped immediately. " +
        "If a Claude subprocess is already in flight it'll finish on " +
        "its own (Claude budget still spent) but the result will be " +
        "discarded."
      : "Remove this queue item?";
    if (!confirm(prompt)) return;
    await api.delete(`/api/v1/jobs/queue/${fetchQueueId}`);
    await refresh();
  }

  async function cancelInMemory(rowId: string) {
    // ActivityRow.id for companion-bus rows is "task:<source>:<item_id>".
    // The backend's bus key is "<source>:<item_id>" — strip the prefix.
    const key = rowId.startsWith("task:") ? rowId.slice("task:".length) : rowId;
    if (
      !confirm(
        "Cancel this chat task? The row will flip to `cancelled` in " +
          "the activity feed. If the underlying Claude subprocess is " +
          "still running, it'll finish on its own — this is registry " +
          "cleanup only.",
      )
    ) {
      return;
    }
    try {
      await api.post("/api/v1/jobs/activity/cancel", { key });
      await refresh();
    } catch (e) {
      alert(
        e instanceof ApiError ? `HTTP ${e.status}` : "Cancel failed.",
      );
    }
  }

  async function dismissByStatus(status: "done" | "error") {
    // DB-backed rows are cleared with ONE server-side bulk delete — the
    // visible list is capped, so per-row deletes couldn't reach older
    // rows (and a 2000-row backlog would mean 2000 round-trips).
    // Companion tasks are in-memory SSE state; drop them locally so the
    // button feels responsive.
    const dbTotal = dbCounts[status] ?? 0;
    const companionTargets = items.filter(
      (i) => i.status === status && i.id.startsWith("task:"),
    );
    const total = dbTotal + companionTargets.length;
    if (total === 0) return;
    if (
      !confirm(
        `Remove ${total} ${status} ${total === 1 ? "row" : "rows"} from the activity feed?`,
      )
    ) {
      return;
    }
    if (dbTotal > 0) {
      try {
        await api.post("/api/v1/jobs/queue/clear", { states: [status] });
      } catch (e) {
        setErr(e instanceof ApiError ? `HTTP ${e.status}` : "Clear failed.");
      }
    }
    if (companionTargets.length > 0) {
      const dropIds = new Set(companionTargets.map((t) => t.id));
      setItems((prev) => prev.filter((p) => !dropIds.has(p.id)));
    }
    await refresh();
  }

  const counts = useMemo(() => {
    // Fetch-queue states come from the server's whole-table counts (the
    // rows list is capped at ~200). Companion bus rows are all present in
    // items (bus registry is capped at 200 server-side) — count those
    // client-side and add them in. DB rows have id "fetch:<n>", bus rows
    // "task:<key>".
    let waiting = dbCounts["waiting"] ?? 0;
    let processing = dbCounts["processing"] ?? 0;
    let done = dbCounts["done"] ?? 0;
    let errored = dbCounts["error"] ?? 0;
    let active = Math.max(0, (dbCounts["queued"] ?? 0) - waiting) + processing;
    let total =
      (dbCounts["queued"] ?? 0) + processing + done + errored;
    // Live (in-memory) tasks — counted server-side over ALL of them.
    const lc = (k: string) => liveCounts[k] ?? 0;
    processing += lc("running");
    active += lc("running");
    done += lc("done");
    errored += lc("error") + lc("stale") + lc("cancelled");
    total += Object.values(liveCounts).reduce((a, b) => a + b, 0);
    return { active, waiting, done, errored, processing, total };
  }, [dbCounts, liveCounts]);

  // The server already filtered and paged.
  const visible = items;

  // Soonest upcoming resume, for the "next resume in N min" hint. The
  // server computes it over the whole table (visible rows are capped);
  // fall back to scanning the visible rows if the field is absent.
  const nextResume = useMemo(() => {
    const now = Date.now();
    if (serverNextResume) {
      const t = new Date(serverNextResume).getTime();
      if (t > now) return t;
    }
    let best: number | null = null;
    for (const it of items) {
      if (!it.resume_after) continue;
      const t = new Date(it.resume_after).getTime();
      if (t > now && (best === null || t < best)) best = t;
    }
    return best;
  }, [items, serverNextResume]);

  return (
    <PageShell
      title="Companion Activity"
      subtitle="URLs waiting to become TrackedJobs, plus a live feed of every Claude task the app fires. Rate-limited items back off and resume automatically."
    >
      <section className="grid grid-cols-2 md:grid-cols-5 gap-3 mb-4">
        <Kpi
          label="Active"
          value={counts.active}
          sub={
            counts.processing > 0
              ? `${counts.processing} processing now`
              : counts.active === 0
                ? "Idle"
                : "Ready to run"
          }
          href={counts.active > 0 ? undefined : undefined}
          tone={counts.processing > 0 ? "primary" : undefined}
        />
        <Kpi
          label="Waiting"
          value={counts.waiting}
          sub={
            counts.waiting > 0 && nextResume
              ? `Next: ${new Date(nextResume).toLocaleTimeString()}`
              : "None cooling down"
          }
          tone={counts.waiting > 0 ? "warn" : undefined}
        />
        <Kpi
          label="Done"
          value={counts.done}
          sub={counts.done > 0 ? "Created tracked jobs" : "—"}
          tone={counts.done > 0 ? "good" : undefined}
        />
        <Kpi
          label="Errored"
          value={counts.errored}
          sub={counts.errored > 0 ? "Needs attention" : "—"}
          tone={counts.errored > 0 ? "danger" : undefined}
        />
        <Kpi
          label="Total"
          value={counts.total}
          sub={counts.total === 0 ? "Queue is empty" : "All rows ever"}
        />
      </section>

      <WorkerParallelismControl />

      <form
        onSubmit={enqueue}
        className="jsp-card p-4 mb-4 grid grid-cols-[1fr_180px_180px_180px_auto] gap-2 items-end"
      >
        <div>
          <label className="jsp-label">New URL</label>
          <input
            className="jsp-input"
            placeholder="https://…"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            disabled={adding}
          />
        </div>
        <div>
          <label className="jsp-label">Preset status</label>
          <select
            className="jsp-input"
            value={desiredStatus}
            onChange={(e) => setDesiredStatus(e.target.value as JobStatus | "")}
            disabled={adding}
          >
            <option value="">— (default: watching)</option>
            {JOB_STATUSES.map((s) => (
              <option key={s}>{s}</option>
            ))}
          </select>
        </div>
        <div>
          <label className="jsp-label">Date applied</label>
          <input
            type="date"
            className="jsp-input"
            value={desiredApplied}
            onChange={(e) => setDesiredApplied(e.target.value)}
            disabled={adding}
          />
        </div>
        <div>
          <label className="jsp-label">Date posted</label>
          <input
            type="date"
            className="jsp-input"
            value={desiredPosted}
            onChange={(e) => setDesiredPosted(e.target.value)}
            disabled={adding}
          />
        </div>
        <button
          type="submit"
          className="jsp-btn-primary"
          disabled={adding || !url.trim()}
        >
          {adding ? "…" : "Queue"}
        </button>
      </form>

      <div className="flex items-center gap-2 mb-3 flex-wrap">
        <FilterPill
          active={filter === "active"}
          count={counts.active}
          label="Active"
          onClick={() => setFilter("active")}
        />
        <FilterPill
          active={filter === "waiting"}
          count={counts.waiting}
          label="Waiting"
          tone="warn"
          onClick={() => setFilter("waiting")}
        />
        <FilterPill
          active={filter === "done"}
          count={counts.done}
          label="Done"
          tone="good"
          onClick={() => setFilter("done")}
        />
        <FilterPill
          active={filter === "error"}
          count={counts.errored}
          label="Errored"
          tone="danger"
          onClick={() => setFilter("error")}
        />
        <FilterPill
          active={filter === "all"}
          count={counts.total}
          label="All"
          onClick={() => setFilter("all")}
        />
        <div className="ml-auto flex items-center gap-2 flex-wrap">
          {counts.done > 0 ? (
            <button
              type="button"
              className="jsp-btn-ghost text-xs"
              onClick={() => dismissByStatus("done")}
              title={`Remove all ${counts.done} completed rows`}
            >
              Dismiss completed ({counts.done})
            </button>
          ) : null}
          {counts.errored > 0 ? (
            <>
              <button
                type="button"
                className="jsp-btn-ghost text-xs"
                onClick={retryAllFailed}
                title={`Re-queue all ${counts.errored} errored rows for another attempt`}
              >
                Retry all failed ({counts.errored})
              </button>
              <button
                type="button"
                className="jsp-btn-ghost text-xs text-corp-danger border-corp-danger/40"
                onClick={() => dismissByStatus("error")}
                title={`Remove all ${counts.errored} errored rows`}
              >
                Dismiss errored ({counts.errored})
              </button>
            </>
          ) : null}
          <button
            type="button"
            className="jsp-btn-ghost text-xs"
            onClick={refresh}
            disabled={loading}
          >
            {loading ? "…" : "Refresh"}
          </button>
        </div>
      </div>
      <div className="flex items-center gap-2 mb-3 flex-wrap">
        <select
          className="jsp-input text-xs w-48"
          value={sourceFilter}
          onChange={(e) => setSourceFilter(e.target.value)}
          aria-label="Filter by task type"
        >
          <option value="">All task types</option>
          {Object.entries(SOURCE_LABEL)
            .filter(([k]) => k !== "score")
            .sort((a, b) => a[1].localeCompare(b[1]))
            .map(([k, label]) => (
              <option key={k} value={k}>
                {label} ({k.replace(/_/g, " ")})
              </option>
            ))}
        </select>
        <input
          className="jsp-input text-xs flex-1 min-w-[12rem]"
          placeholder="Search label, URL or error…"
          value={qInput}
          onChange={(e) => setQInput(e.target.value)}
        />
        <span className="text-[11px] text-corp-muted">
          {filteredTotal} matching
        </span>
      </div>

      {err ? (
        <div className="jsp-card p-3 mb-3 text-sm text-corp-danger">{err}</div>
      ) : null}

      <LiveStreamPanel />


      {visible.length === 0 ? (
        <div className="jsp-card p-6 text-sm text-corp-muted">
          {filter === "active"
            ? "No active items. Queue a URL above to get started."
            : "No items in this view."}
        </div>
      ) : (
        <ul className="jsp-card divide-y divide-corp-border overflow-hidden">
          {visible.map((it) => (
            <QueueRow
              key={it.id}
              item={it}
              onRetry={() => {
                if (it.fetch_queue_id != null) void retry(it.fetch_queue_id);
              }}
              onRemove={() => {
                if (it.fetch_queue_id != null) void remove(it.fetch_queue_id);
              }}
              onCancelInMemory={() => void cancelInMemory(it.id)}
            />
          ))}
        </ul>
      )}
      <Paginator
        page={page}
        pageSize={pageSize}
        setPage={setPage}
        setPageSize={setPageSize}
        total={filteredTotal}
        totalPages={pageSize === "all" ? 1 : Math.max(1, Math.ceil(filteredTotal / pageSize))}
        className="px-1 py-2"
      />
    </PageShell>
  );
}

function Kpi({
  label,
  value,
  sub,
  tone,
  href,
}: {
  label: string;
  value: number | string;
  sub?: string;
  tone?: "good" | "warn" | "danger" | "primary";
  href?: string;
}) {
  const toneClass =
    tone === "good"
      ? "text-emerald-300"
      : tone === "warn"
        ? "text-corp-accent2"
        : tone === "danger"
          ? "text-corp-danger"
          : "text-corp-accent";
  const body = (
    <div className="jsp-card p-4 h-full">
      <div className="text-[10px] uppercase tracking-wider text-corp-muted">
        {label}
      </div>
      <div className={`text-2xl font-semibold mt-1 ${toneClass}`}>{value}</div>
      {sub ? <div className="text-[11px] text-corp-muted mt-0.5">{sub}</div> : null}
    </div>
  );
  return href ? (
    <Link href={href} className="block hover:opacity-90">
      {body}
    </Link>
  ) : (
    body
  );
}

function FilterPill({
  label,
  count,
  active,
  tone,
  onClick,
}: {
  label: string;
  count: number;
  active: boolean;
  tone?: "good" | "warn" | "danger";
  onClick: () => void;
}) {
  const activeClass = active
    ? tone === "good"
      ? "bg-emerald-500/25 text-emerald-300 border-emerald-500/40"
      : tone === "warn"
        ? "bg-corp-accent2/25 text-corp-accent2 border-corp-accent2/40"
        : tone === "danger"
          ? "bg-corp-danger/20 text-corp-danger border-corp-danger/40"
          : "bg-corp-accent/25 text-corp-accent border-corp-accent/40"
    : "bg-corp-surface2 text-corp-muted border-corp-border hover:text-corp-text";
  return (
    <button
      type="button"
      onClick={onClick}
      className={`px-2.5 py-1 rounded-md text-xs uppercase tracking-wider border ${activeClass}`}
    >
      {label} <span className="opacity-70">{count}</span>
    </button>
  );
}

function QueueRow({
  item,
  onRetry,
  onRemove,
  onCancelInMemory,
}: {
  item: ActivityRow;
  onRetry: () => void;
  onRemove: () => void;
  onCancelInMemory: () => void;
}) {
  const waiting = isWaiting(item);
  const pillClass = waiting
    ? WAITING_STYLE
    : STATUS_STYLES[item.status] ??
      "bg-corp-surface2 text-corp-muted border-corp-border";
  const pillText = waiting ? "waiting" : item.status;

  const resumeIn = item.resume_after
    ? Math.max(0, Math.floor((new Date(item.resume_after).getTime() - Date.now()) / 60000))
    : null;
  // Pretty-format multi-hour waits — "4h 58m" instead of "298 min".
  const resumeInPretty =
    resumeIn == null
      ? null
      : resumeIn >= 60
        ? `${Math.floor(resumeIn / 60)}h ${resumeIn % 60}m`
        : `${resumeIn}m`;

  const srcLabel = SOURCE_LABEL[item.source] ?? item.source.toUpperCase();
  const srcColor =
    SOURCE_COLOR[item.source] ??
    "bg-corp-surface2 text-corp-muted border-corp-border";

  // Build-from-Bright-Data rows show their label ("Build from Bright Data data → title"), not the URL.
  const isCompanion = item.kind === "companion" || item.source === "bd_build";
  const isJev = item.source === "jev";

  // Cost formatted as $0.0023 if present.
  const costStr =
    item.cost_usd != null
      ? `$${item.cost_usd < 0.01 ? item.cost_usd.toFixed(4) : item.cost_usd.toFixed(2)}`
      : null;
  const durationStr =
    item.duration_ms != null ? `${(item.duration_ms / 1000).toFixed(1)}s` : null;

  return (
    <li
      className={`flex items-start gap-3 py-3 px-4 ${
        isJev ? "border-l-2 border-orange-500/60 bg-orange-500/5" : ""
      }`}
    >
      <span
        className={`inline-block px-2 py-0.5 rounded text-[10px] uppercase tracking-wider border shrink-0 mt-0.5 ${pillClass}`}
      >
        {pillText}
      </span>
      <span
        className={`inline-block px-2 py-0.5 rounded text-[10px] uppercase tracking-wider border shrink-0 mt-0.5 ${srcColor}`}
      >
        {srcLabel}
      </span>
      <div className="min-w-0 flex-1">
        <div className="text-sm truncate">
          {isCompanion ? (
            <span>{item.label}</span>
          ) : item.url ? (
            <a
              href={item.url}
              target="_blank"
              rel="noopener noreferrer"
              className="hover:text-corp-accent"
            >
              {item.url}
            </a>
          ) : (
            <span className="text-corp-muted">{item.label}</span>
          )}
        </div>
        <div className="text-[11px] text-corp-muted mt-1 flex flex-wrap gap-x-3 gap-y-0.5">
          {item.attempts != null ? (
            <span>
              {item.attempts} attempt{item.attempts === 1 ? "" : "s"}
            </span>
          ) : null}
          {item.started_at ? (
            <span>
              started {new Date(item.started_at).toLocaleTimeString()}
            </span>
          ) : null}
          {item.updated_at && item.updated_at !== item.started_at ? (
            <span>
              last event {new Date(item.updated_at).toLocaleTimeString()}
            </span>
          ) : null}
          {item.last_tool ? <span>tool: {item.last_tool}</span> : null}
          {durationStr ? <span>{durationStr}</span> : null}
          {costStr ? <span>{costStr}</span> : null}
          {item.num_turns != null ? <span>{item.num_turns} turns</span> : null}
        </div>
        {item.last_text &&
        item.status !== "error" &&
        // Jev's final line is its verdict ("Fit 72 · GO"), worth keeping.
        (item.status !== "done" || isJev) ? (
          <div className="text-xs text-corp-text/80 mt-1 italic truncate">
            {item.last_text}
          </div>
        ) : null}
        {waiting && item.resume_after ? (
          <div className="text-xs text-corp-accent2 mt-1">
            Resumes {new Date(item.resume_after).toLocaleString()}{" "}
            {resumeInPretty ? `(in ${resumeInPretty})` : ""}
            {item.error ? ` · ${item.error}` : ""}
          </div>
        ) : item.status === "error" && item.error ? (
          <div className="text-xs text-corp-danger mt-1 whitespace-pre-wrap">
            {item.error}
          </div>
        ) : null}
        {item.tracked_job_id ? (
          <div className="text-xs mt-1">
            <Link
              href={`/jobs/${item.tracked_job_id}`}
              className="text-corp-accent hover:underline"
            >
              → Open job #{item.tracked_job_id}
            </Link>
          </div>
        ) : null}
      </div>
      <div className="flex gap-1 shrink-0">
        {/* Retry / Cancel / Remove all act on any DB-backed row
            (fetch / score / tailor / humanize / org_research). The
            classifier upstream calls non-fetch rows "companion" for
            grouping, but they all live in job_fetch_queue and the
            backend endpoints handle any kind. */}
        {item.status === "error" && item.fetch_queue_id != null ? (
          <button
            className="jsp-btn-ghost text-xs"
            onClick={onRetry}
            title="Reset state to queued, clear the error, and let the worker pick it up again."
          >
            Retry
          </button>
        ) : null}
        {item.fetch_queue_id != null ? (
          isActive(item) ? (
            <button
              className="jsp-btn-ghost text-xs text-corp-accent2 border-corp-accent2/40"
              onClick={onRemove}
              title={
                item.status === "processing" || item.status === "running"
                  ? "Cancel — removes the row now. Note: a Claude subprocess already in flight will keep running until it finishes; the result just won't be saved."
                  : "Cancel — remove this task before it runs."
              }
            >
              Cancel
            </button>
          ) : (
            <button
              className="jsp-btn-ghost text-xs text-corp-danger border-corp-danger/40"
              onClick={onRemove}
              title="Remove from queue history"
            >
              ×
            </button>
          )
        ) : null}
        {/* In-memory companion-bus rows (chat tasks, etc.) have no
            fetch_queue_id but still need a way to clear stuck
            entries. Cancel flips the bus registry to
            status=cancelled — the underlying subprocess (if still
            running) finishes on its own; this is purely a registry
            cleanup so the user can move on. */}
        {item.fetch_queue_id == null &&
        item.kind === "companion" &&
        isActive(item) ? (
          <button
            className="jsp-btn-ghost text-xs text-corp-accent2 border-corp-accent2/40"
            onClick={onCancelInMemory}
            title="Mark this stuck chat task as cancelled in the activity registry."
          >
            Cancel
          </button>
        ) : null}
      </div>
    </li>
  );
}

// ---------- Live stream panel ----------------------------------------------

type StreamEvent = {
  kind:
    | "subscribed"
    | "start"
    | "system"
    | "text"
    | "tool_use"
    | "result"
    | "done"
    | "error";
  source?: string;             // "fetch" / "jd_analyze" / "jd_analyze_batch" / ...
  item_id?: number | string;
  label?: string;              // human-readable task description
  url?: string;
  text?: string;
  tool?: string;
  input?: Record<string, unknown>;
  cost_usd?: number | null;
  duration_ms?: number | null;
  num_turns?: number | null;
  created_tracked_job_id?: number | null;
  t?: string;
};

const SOURCE_LABEL: Record<string, string> = {
  fetch: "FETCH",
  score: "SCORE",
  jd_analyze: "SCORE",
  jd_analyze_batch: "SCORE",
  companion: "CHAT",
  tailor_resume: "RESUME",
  tailor_cover_letter: "COVER",
  tailor_outreach_email: "EMAIL",
  tailor_thank_you: "EMAIL",
  tailor_followup: "EMAIL",
  tailor_other: "DOC",
  tailor_portfolio: "DOC",
  tailor_reference: "DOC",
  humanize: "HUMANIZE",
  selection_rewrite: "EDIT",
  selection_answer: "EDIT",
  selection_new_document: "EDIT",
  interview_prep: "INTERVIEW",
  interview_retro: "RETRO",
  strategy: "STRATEGY",
  org_research: "RESEARCH",
  autofill: "AUTOFILL",
  resume_ingest: "INGEST",
  jev: "JEV",
  bd_build: "BUILD",
};
const SOURCE_COLOR: Record<string, string> = {
  fetch: "bg-sky-500/25 text-sky-300 border-sky-500/40",
  jd_analyze: "bg-corp-accent2/25 text-corp-accent2 border-corp-accent2/40",
  jd_analyze_batch: "bg-corp-accent2/25 text-corp-accent2 border-corp-accent2/40",
  companion: "bg-corp-accent/25 text-corp-accent border-corp-accent/40",
  tailor_resume: "bg-emerald-500/25 text-emerald-300 border-emerald-500/40",
  tailor_cover_letter: "bg-emerald-500/25 text-emerald-300 border-emerald-500/40",
  tailor_outreach_email: "bg-teal-500/25 text-teal-300 border-teal-500/40",
  tailor_thank_you: "bg-teal-500/25 text-teal-300 border-teal-500/40",
  tailor_followup: "bg-teal-500/25 text-teal-300 border-teal-500/40",
  tailor_other: "bg-emerald-500/25 text-emerald-300 border-emerald-500/40",
  tailor_portfolio: "bg-emerald-500/25 text-emerald-300 border-emerald-500/40",
  tailor_reference: "bg-emerald-500/25 text-emerald-300 border-emerald-500/40",
  humanize: "bg-indigo-500/25 text-indigo-300 border-indigo-500/40",
  selection_rewrite: "bg-violet-500/25 text-violet-300 border-violet-500/40",
  selection_answer: "bg-violet-500/25 text-violet-300 border-violet-500/40",
  selection_new_document: "bg-violet-500/25 text-violet-300 border-violet-500/40",
  interview_prep: "bg-rose-500/25 text-rose-300 border-rose-500/40",
  interview_retro: "bg-rose-500/25 text-rose-300 border-rose-500/40",
  strategy: "bg-amber-500/25 text-amber-300 border-amber-500/40",
  org_research: "bg-cyan-500/25 text-cyan-300 border-cyan-500/40",
  autofill: "bg-fuchsia-500/25 text-fuchsia-300 border-fuchsia-500/40",
  resume_ingest: "bg-lime-500/25 text-lime-300 border-lime-500/40",
  jev: "bg-orange-500/25 text-orange-300 border-orange-500/40",
  // Tracked job built from Bright Data's stored record — no page fetch.
  bd_build: "bg-emerald-500/25 text-emerald-300 border-emerald-500/40",
};

function LiveStreamPanel() {
  const [open, setOpen] = useState(false);
  const [events, setEvents] = useState<StreamEvent[]>([]);
  const [connected, setConnected] = useState(false);
  const [paused, setPaused] = useState(false);
  const esRef = useRef<EventSource | null>(null);
  const logRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) {
      esRef.current?.close();
      esRef.current = null;
      setConnected(false);
      return;
    }
    const es = new EventSource(apiUrl("/api/v1/jobs/queue/stream"), {
      withCredentials: true,
    });
    esRef.current = es;
    es.onopen = () => setConnected(true);
    es.onerror = () => setConnected(false);
    es.onmessage = (m) => {
      try {
        const ev = JSON.parse(m.data) as StreamEvent;
        setEvents((prev) => {
          const next = [...prev, ev];
          // Cap to last 500 so the DOM doesn't balloon.
          return next.length > 500 ? next.slice(next.length - 500) : next;
        });
      } catch {
        /* ignore */
      }
    };
    return () => {
      es.close();
      esRef.current = null;
    };
  }, [open]);

  // Auto-scroll to the bottom unless the user paused.
  useEffect(() => {
    if (paused) return;
    if (logRef.current) {
      logRef.current.scrollTop = logRef.current.scrollHeight;
    }
  }, [events.length, paused]);

  return (
    <section className="jsp-card mb-3">
      <header
        className="flex items-center justify-between px-3 py-2 cursor-pointer select-none"
        onClick={() => setOpen((v) => !v)}
      >
        <div className="flex items-center gap-2">
          <h3 className="text-sm uppercase tracking-wider text-corp-muted">
            Live stream
          </h3>
          {open ? (
            <span
              className={`text-[10px] px-1.5 py-0.5 rounded border ${
                connected
                  ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/40"
                  : "bg-corp-surface2 text-corp-muted border-corp-border"
              }`}
            >
              {connected ? "● connected" : "○ reconnecting"}
            </span>
          ) : (
            <span className="text-[11px] text-corp-muted">
              Watch the Companion narrate what it&apos;s doing as it processes queue items.
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          {open ? (
            <>
              <button
                type="button"
                className="jsp-btn-ghost text-xs"
                onClick={(e) => {
                  e.stopPropagation();
                  setPaused((v) => !v);
                }}
              >
                {paused ? "Resume auto-scroll" : "Pause auto-scroll"}
              </button>
              <button
                type="button"
                className="jsp-btn-ghost text-xs"
                onClick={(e) => {
                  e.stopPropagation();
                  setEvents([]);
                }}
              >
                Clear
              </button>
            </>
          ) : null}
          <button type="button" className="jsp-btn-ghost text-xs">
            {open ? "Hide" : "Show"}
          </button>
        </div>
      </header>
      {open ? (
        <div
          ref={logRef}
          className="border-t border-corp-border bg-corp-bg font-mono text-[11px] leading-relaxed p-3 max-h-80 overflow-auto whitespace-pre-wrap"
        >
          {events.length === 0 ? (
            <div className="text-corp-muted italic">
              Waiting for the next item to run… (enqueue a URL or wait for a
              queued item to start)
            </div>
          ) : (
            events.map((ev, i) => <StreamLine key={i} ev={ev} />)
          )}
        </div>
      ) : null}
    </section>
  );
}

function StreamLine({ ev }: { ev: StreamEvent }) {
  const ts = ev.t ? new Date(ev.t).toLocaleTimeString() : "";
  const srcLabel = ev.source ? SOURCE_LABEL[ev.source] ?? ev.source.toUpperCase() : null;
  const srcColor = ev.source ? SOURCE_COLOR[ev.source] ?? "bg-corp-surface2 text-corp-muted border-corp-border" : "";

  const header = (
    <span className="inline-flex items-center gap-1 mr-1">
      <span className="text-corp-muted">[{ts}]</span>
      {srcLabel ? (
        <span className={`px-1 rounded border text-[10px] ${srcColor}`}>{srcLabel}</span>
      ) : null}
      {ev.item_id ? (
        <span className="text-corp-muted">{String(ev.item_id)}</span>
      ) : null}
    </span>
  );

  if (ev.kind === "start") {
    return (
      <div className="text-corp-accent">
        {header}▶ start · {ev.label ?? ev.url}
      </div>
    );
  }
  if (ev.kind === "system") {
    return (
      <div className="text-corp-muted">
        {header}· {ev.text}
      </div>
    );
  }
  if (ev.kind === "subscribed") {
    return (
      <div className="text-corp-muted italic">
        [{ts}] — stream connected
      </div>
    );
  }
  if (ev.kind === "text") {
    return (
      <div className="text-corp-text">
        {header}{ev.text}
      </div>
    );
  }
  if (ev.kind === "tool_use") {
    const inp =
      ev.input && Object.keys(ev.input).length
        ? " " + JSON.stringify(ev.input)
        : "";
    return (
      <div className="text-sky-300">
        {header}● {ev.tool}
        {inp}
      </div>
    );
  }
  if (ev.kind === "result") {
    const bits: string[] = [];
    if (ev.num_turns) bits.push(`${ev.num_turns} turn${ev.num_turns === 1 ? "" : "s"}`);
    if (ev.duration_ms)
      bits.push(
        ev.duration_ms >= 1000 ? `${(ev.duration_ms / 1000).toFixed(1)}s` : `${ev.duration_ms}ms`,
      );
    if (ev.cost_usd && ev.cost_usd > 0) bits.push(`$${ev.cost_usd.toFixed(3)}`);
    return (
      <div className="text-corp-muted italic">
        {header}✓ result · {bits.join(" · ") || "ok"}
      </div>
    );
  }
  if (ev.kind === "done") {
    return (
      <div className="text-emerald-300">
        {header}✓ done
        {ev.created_tracked_job_id ? ` — tracked job #${ev.created_tracked_job_id}` : ""}
      </div>
    );
  }
  if (ev.kind === "error") {
    return (
      <div className="text-corp-danger">
        {header}✗ {ev.text}
      </div>
    );
  }
  return (
    <div className="text-corp-muted">
      {header}{JSON.stringify(ev)}
    </div>
  );
}

// ---------- Worker parallelism control --------------------------------------

type LaneKey = "max_parallel" | "max_parallel_build" | "max_parallel_jev";

type WorkerSettings = {
  max_parallel: number; // LLM lane
  max_parallel_build: number;
  max_parallel_jev: number;
  lanes?: Record<string, { running: number; limit: number }>;
  min: number;
  max: number;
};

// Independent lanes: tasks that never call an LLM run in their own slots
// and don't wait behind (or crowd out) Claude work.
const LANE_FIELDS: { key: LaneKey; lane: string; label: string; help: string }[] = [
  {
    key: "max_parallel",
    lane: "llm",
    label: "AI tasks",
    help: "Anything that may call a model (fetch + parse, tailoring, AI scoring, research…). Each Claude slot is a ~0.5–1 GB subprocess.",
  },
  {
    key: "max_parallel_build",
    lane: "build",
    label: "Bright Data builds",
    help: "Lead → tracked job from the stored Bright Data record. No page fetch, no LLM — light.",
  },
  {
    key: "max_parallel_jev",
    lane: "jev",
    label: "Jev scoring",
    help: "Scoring when a Jev key is set: one HTTP call to Jev, no LLM. Also caps concurrent Jev calls overall.",
  },
];

function WorkerParallelismControl() {
  const [settings, setSettings] = useState<WorkerSettings | null>(null);
  const [saving, setSaving] = useState(false);
  const [draft, setDraft] = useState<Record<LaneKey, number>>({
    max_parallel: 1,
    max_parallel_build: 4,
    max_parallel_jev: 4,
  });
  const [err, setErr] = useState<string | null>(null);
  const [savedAt, setSavedAt] = useState<number | null>(null);

  async function load(resetDraft: boolean) {
    try {
      const s = await api.get<WorkerSettings>("/api/v1/jobs/worker-settings");
      setSettings(s);
      if (resetDraft)
        setDraft({
          max_parallel: s.max_parallel,
          max_parallel_build: s.max_parallel_build,
          max_parallel_jev: s.max_parallel_jev,
        });
    } catch {
      // Non-fatal — just hides the control if it fails.
    }
  }

  useEffect(() => {
    void load(true);
    // Live "running" counts per lane.
    const t = setInterval(() => {
      if (!document.hidden) void load(false);
    }, 5000);
    return () => clearInterval(t);
  }, []);

  if (!settings) return null;
  const dirty = LANE_FIELDS.some(({ key }) => draft[key] !== settings[key]);

  async function save() {
    setSaving(true);
    setErr(null);
    try {
      const s = await api.put<WorkerSettings>("/api/v1/jobs/worker-settings", draft);
      setSettings((prev) => ({ ...(prev ?? s), ...s }));
      setDraft({
        max_parallel: s.max_parallel,
        max_parallel_build: s.max_parallel_build,
        max_parallel_jev: s.max_parallel_jev,
      });
      setSavedAt(Date.now());
      setTimeout(() => setSavedAt(null), 2500);
    } catch (e) {
      setErr(e instanceof ApiError ? `HTTP ${e.status}` : "Save failed");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="jsp-card p-3 mb-4 space-y-2">
      <div className="flex items-center gap-2">
        <span className="text-sm font-medium">Parallel tasks</span>
        <span className="text-[11px] text-corp-muted">
          per lane — each runs independently. Takes effect on the next free slot. Range{" "}
          {settings.min}–{settings.max}.
        </span>
        <div className="ml-auto flex items-center gap-2">
          {savedAt ? <span className="text-[11px] text-corp-ok">Saved.</span> : null}
          {err ? <span className="text-[11px] text-corp-danger">{err}</span> : null}
          <button
            type="button"
            className="jsp-btn-primary text-xs"
            onClick={save}
            disabled={saving || !dirty}
          >
            {saving ? "Saving…" : "Save"}
          </button>
        </div>
      </div>
      <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
        {LANE_FIELDS.map(({ key, lane, label, help }) => (
          <div key={key} className="rounded border border-corp-border p-2 space-y-1">
            <div className="flex items-center gap-2">
              <label className="jsp-label mb-0">{label}</label>
              <span className="text-[11px] text-corp-muted ml-auto">
                {settings.lanes?.[lane]?.running ?? 0} running
              </span>
            </div>
            <input
              type="number"
              min={settings.min}
              max={settings.max}
              value={draft[key]}
              onChange={(e) => {
                const n = Number(e.target.value);
                if (Number.isFinite(n)) setDraft((d) => ({ ...d, [key]: n }));
              }}
              disabled={saving}
              className="jsp-input w-20"
            />
            <p className="text-[11px] text-corp-muted">{help}</p>
          </div>
        ))}
      </div>
    </div>
  );
}
