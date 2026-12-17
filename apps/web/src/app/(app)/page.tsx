"use client";

import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { PageShell } from "@/components/PageShell";
import { StatusBadge } from "@/components/StatusBadge";
import { PipelineSankey } from "./_PipelineSankey";
import { api, ApiError } from "@/lib/api";
import {
  JOB_STATUSES,
  type JobStatus,
  type JobLite,
  type UserOut,
} from "@/lib/types";

const ACTIVE_STATUSES: JobStatus[] = [
  "applied",
  "responded",
  "screening",
  "interviewing",
  "assessment",
  "offer",
];

const POST_APPLY_STATUSES: JobStatus[] = [
  "responded",
  "screening",
  "interviewing",
  "assessment",
  "offer",
  "won",
];

// Standard application pipeline — lanes in the funnel, in order.
const FUNNEL: JobStatus[] = [
  "watching",
  "interested",
  "applied",
  "responded",
  "screening",
  "interviewing",
  "assessment",
  "offer",
  "won",
];

export default function DashboardPage() {
  const router = useRouter();
  const [user, setUser] = useState<UserOut | null>(null);
  const [jobs, setJobs] = useState<JobLite[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    Promise.all([
      api.cached<UserOut>("/api/v1/auth/me", 300_000),
      api.cached<JobLite[]>("/api/v1/jobs/lite", 30_000),
    ])
      .then(([u, js]) => {
        setUser(u);
        setJobs(js);
        setLoading(false);
      })
      .catch((err) => {
        if (err instanceof ApiError && err.status === 401) {
          router.replace("/login");
        } else {
          setLoading(false);
        }
      });
  }, [router]);

  const metrics = useMemo(() => computeMetrics(jobs), [jobs]);

  if (loading) {
    return (
      <PageShell title="Dashboard">
        <p className="text-corp-muted">Loading your corporate record...</p>
      </PageShell>
    );
  }

  const hasAnyJobs = jobs.length > 0;

  return (
    <PageShell
      title="Dashboard"
      subtitle={`Welcome back, ${user?.display_name ?? "valued applicant"}. Today promises opportunity, probably.`}
    >
      <section className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-3 mb-4">
        <Kpi
          label="To review"
          value={metrics.statusCounts.get("to_review") ?? 0}
          sub={
            (metrics.statusCounts.get("to_review") ?? 0) > 0
              ? "Click to triage →"
              : "Queue is clear"
          }
          href="/jobs/pipeline"
          tone={
            (metrics.statusCounts.get("to_review") ?? 0) > 0 ? "warn" : undefined
          }
        />
        <Kpi
          label="Ready to apply"
          value={metrics.statusCounts.get("interested") ?? 0}
          sub={
            (metrics.statusCounts.get("interested") ?? 0) > 0
              ? "Click to start applying →"
              : "Nothing queued"
          }
          href="/jobs/pipeline"
        />
        <Kpi
          label="Active applications"
          value={metrics.activeCount}
          sub={
            metrics.activeCount > 0
              ? `of ${jobs.length} tracked`
              : "Add your first job →"
          }
          href="/jobs"
        />
        <Kpi
          label="Offers won"
          value={metrics.wonCount}
          sub={metrics.wonCount > 0 ? "Congrats." : "Patience is an asset."}
          tone={metrics.wonCount > 0 ? "good" : undefined}
        />
        <Kpi
          label="Applied this week"
          value={metrics.appliedThisWeek}
          sub={
            metrics.appliedThisWeek > 0
              ? `${metrics.appliedLast30Days} in last 30 days`
              : "Pace is a choice."
          }
        />
      </section>

      {hasAnyJobs ? (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <section className="jsp-card p-5">
            <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-3">
              Status distribution
            </h2>
            <StatusBarChart counts={metrics.statusCounts} />
            {metrics.ghostedCount > 0 ? (
              <p className="text-[11px] text-corp-muted mt-1.5">
                Lost includes {metrics.ghostedCount} ghosted.
              </p>
            ) : null}
          </section>

          <section className="jsp-card p-5">
            <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-3">
              Where jobs are now
            </h2>
            <FunnelChart counts={metrics.funnelCounts} />
          </section>

          <section className="md:col-span-2">
            <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-3 mt-2">
              Lifetime record
            </h2>
            <LifetimePanel />
          </section>

          <section className="jsp-card p-5 md:col-span-2">
            <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-3">
              How jobs moved through the pipeline
            </h2>
            <PipelineSankey />
          </section>

          <section className="jsp-card p-5 md:col-span-2">
            <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-3">
              Activity — last 30 days
            </h2>
            <ActivitySparkline series={metrics.activitySeries} />
          </section>

          <section className="jsp-card p-5 md:col-span-2">
            <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-3">
              Application-to-response funnel by source
            </h2>
            <SourceFunnelPanel />
          </section>
        </div>
      ) : (
        <section className="jsp-card p-5">
          <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-3">
            Metrics
          </h2>
          <p className="text-sm text-corp-muted">
            Charts will populate once you have tracked jobs. Open the{" "}
            <Link href="/jobs" className="text-corp-accent hover:underline">
              Job Tracker
            </Link>{" "}
            and add your first application.
          </p>
        </section>
      )}

      <StrategyPanel />

      <section className="jsp-card p-5 mt-4">
        <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-3">
          Quick actions
        </h2>
        <div className="flex flex-wrap gap-2">
          <Link className="jsp-btn-ghost" href="/jobs">
            Track a new job
          </Link>
          <Link className="jsp-btn-ghost" href="/history">
            Update history
          </Link>
          <Link className="jsp-btn-ghost" href="/companion">
            Chat with Companion
          </Link>
          <Link className="jsp-btn-ghost" href="/studio">
            Open Document Studio
          </Link>
          <Link className="jsp-btn-ghost" href="/studio">
            Writing samples
          </Link>
        </div>
      </section>
    </PageShell>
  );
}

// ---------- metrics ---------------------------------------------------------

type Metrics = {
  activeCount: number;
  appliedCount: number;
  postApplyCount: number;
  responseRate: number | null;
  wonCount: number;
  appliedThisWeek: number;
  appliedLast30Days: number;
  statusCounts: Map<JobStatus, number>;
  // How many of the "lost" count are ghosted jobs.
  ghostedCount: number;
  funnelCounts: Array<{ status: JobStatus; count: number }>;
  activitySeries: Array<{ date: string; count: number }>;
};

function computeMetrics(jobs: JobLite[]): Metrics {
  // The dashboard counts ghosted as lost (an application nobody answered
  // is an application lost); the tracker keeps them distinct.
  const statusCounts = new Map<JobStatus, number>();
  for (const s of JOB_STATUSES) statusCounts.set(s, 0);
  let ghostedCount = 0;
  for (const j of jobs) {
    const s: JobStatus = j.status === "ghosted" ? "lost" : j.status;
    if (j.status === "ghosted") ghostedCount += 1;
    statusCounts.set(s, (statusCounts.get(s) ?? 0) + 1);
  }

  const activeCount = ACTIVE_STATUSES.reduce(
    (sum, s) => sum + (statusCounts.get(s) ?? 0),
    0,
  );
  const appliedCount = jobs.filter((j) => j.date_applied).length;
  const postApplyCount = jobs.filter(
    (j) => j.date_applied && POST_APPLY_STATUSES.includes(j.status),
  ).length;
  const responseRate =
    appliedCount > 0 ? Math.round((postApplyCount / appliedCount) * 100) : null;
  const wonCount = statusCounts.get("won") ?? 0;

  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const weekAgo = new Date(today);
  weekAgo.setDate(weekAgo.getDate() - 7);
  const thirtyAgo = new Date(today);
  thirtyAgo.setDate(thirtyAgo.getDate() - 30);

  const appliedThisWeek = jobs.filter(
    (j) => j.date_applied && new Date(j.date_applied) >= weekAgo,
  ).length;
  const appliedLast30Days = jobs.filter(
    (j) => j.date_applied && new Date(j.date_applied) >= thirtyAgo,
  ).length;

  // Activity series: updated_at counts per day for last 30 days.
  const dayBuckets = new Map<string, number>();
  for (let i = 0; i < 30; i++) {
    const d = new Date(today);
    d.setDate(d.getDate() - (29 - i));
    dayBuckets.set(d.toISOString().slice(0, 10), 0);
  }
  for (const j of jobs) {
    const key = new Date(j.updated_at).toISOString().slice(0, 10);
    if (dayBuckets.has(key)) {
      dayBuckets.set(key, (dayBuckets.get(key) ?? 0) + 1);
    }
  }
  const activitySeries = Array.from(dayBuckets.entries()).map(([date, count]) => ({
    date,
    count,
  }));

  const funnelCounts = FUNNEL.map((s) => ({
    status: s,
    count: statusCounts.get(s) ?? 0,
  }));

  return {
    activeCount,
    appliedCount,
    postApplyCount,
    responseRate,
    wonCount,
    appliedThisWeek,
    appliedLast30Days,
    statusCounts,
    ghostedCount,
    funnelCounts,
    activitySeries,
  };
}

// ---------- primitives ------------------------------------------------------

function Kpi({
  label,
  value,
  sub,
  href,
  tone,
}: {
  label: string;
  value: number | string;
  sub?: string;
  href?: string;
  tone?: "good" | "warn";
}) {
  const toneClass =
    tone === "good"
      ? "text-emerald-300"
      : tone === "warn"
        ? "text-corp-accent2"
        : "text-corp-accent";
  const body = (
    <div className="jsp-card p-5 h-full">
      <div className="text-xs text-corp-muted uppercase tracking-wider">{label}</div>
      <div className={`text-3xl font-semibold ${toneClass} mt-2`}>{value}</div>
      {sub ? <div className="text-xs text-corp-muted mt-1">{sub}</div> : null}
    </div>
  );
  if (href) {
    return (
      <Link href={href} className="block hover:opacity-90 transition-opacity">
        {body}
      </Link>
    );
  }
  return body;
}

function StatusBarChart({ counts }: { counts: Map<JobStatus, number> }) {
  const entries = JOB_STATUSES.map((s) => [s, counts.get(s) ?? 0] as const).filter(
    ([, n]) => n > 0,
  );
  if (entries.length === 0) {
    return <p className="text-sm text-corp-muted">No data yet.</p>;
  }
  const max = Math.max(...entries.map(([, n]) => n), 1);
  return (
    <div className="space-y-1.5">
      {entries.map(([s, n]) => {
        const pct = Math.max(4, Math.round((n / max) * 100));
        return (
          <div key={s} className="flex items-center gap-2">
            <div className="w-28 shrink-0">
              <StatusBadge status={s} />
            </div>
            <div className="flex-1 bg-corp-surface2 rounded h-5 overflow-hidden border border-corp-border">
              <div
                className="h-full bg-corp-accent/60"
                style={{ width: `${pct}%` }}
              />
            </div>
            <div className="text-sm w-8 text-right tabular-nums">{n}</div>
          </div>
        );
      })}
    </div>
  );
}

function FunnelChart({
  counts,
}: {
  counts: Array<{ status: JobStatus; count: number }>;
}) {
  const max = Math.max(...counts.map((c) => c.count), 1);
  const nonZero = counts.filter((c) => c.count > 0);
  if (nonZero.length === 0) {
    return (
      <p className="text-sm text-corp-muted">
        Move jobs through statuses and the funnel populates automatically.
      </p>
    );
  }
  return (
    <div className="space-y-1">
      {counts.map(({ status, count }) => {
        const pct = count === 0 ? 2 : Math.max(6, Math.round((count / max) * 100));
        const muted = count === 0;
        return (
          <div
            key={status}
            className={`flex items-center gap-2 ${muted ? "opacity-40" : ""}`}
          >
            <div className="w-28 shrink-0">
              <StatusBadge status={status} />
            </div>
            <div className="flex-1 bg-corp-surface2 rounded h-6 overflow-hidden border border-corp-border relative">
              <div
                className="h-full bg-corp-accent/40 border-r border-corp-accent/70"
                style={{ width: `${pct}%` }}
              />
              <span className="absolute inset-0 flex items-center px-2 text-xs tabular-nums">
                {count}
              </span>
            </div>
          </div>
        );
      })}
    </div>
  );
}

function ActivitySparkline({
  series,
}: {
  series: Array<{ date: string; count: number }>;
}) {
  const total = series.reduce((s, p) => s + p.count, 0);
  if (total === 0) {
    return (
      <p className="text-sm text-corp-muted">
        No updates in the last 30 days yet.
      </p>
    );
  }
  const max = Math.max(...series.map((p) => p.count), 1);
  const w = 800;
  const h = 120;
  const padY = 8;
  const barW = w / series.length;
  return (
    <div className="overflow-x-auto">
      <svg
        viewBox={`0 0 ${w} ${h}`}
        className="w-full"
        preserveAspectRatio="xMidYMid meet"
      >
        {series.map((p, i) => {
          const barH = (p.count / max) * (h - padY * 2);
          const x = i * barW + 1;
          const y = h - padY - barH;
          return (
            <g key={p.date}>
              <rect
                x={x}
                y={y}
                width={Math.max(1, barW - 2)}
                height={Math.max(1, barH)}
                className="fill-corp-accent/70"
              />
              <title>
                {p.date}: {p.count} update{p.count === 1 ? "" : "s"}
              </title>
            </g>
          );
        })}
        <line
          x1={0}
          y1={h - padY}
          x2={w}
          y2={h - padY}
          className="stroke-corp-border"
          strokeWidth={0.5}
        />
      </svg>
      <div className="flex justify-between text-[10px] text-corp-muted mt-1">
        <span>{series[0]?.date}</span>
        <span>{total} updates</span>
        <span>{series[series.length - 1]?.date}</span>
      </div>
    </div>
  );
}

type StrategyResult = {
  headline: string;
  working_well: string[];
  struggling: string[];
  next_actions: string[];
  risks: string[];
  warning?: string | null;
};

/** Application-to-response funnel grouped by source_platform — answers
 * "where am I getting traction?" Shows a tiny per-source bar chart with
 * absolute counts and rate-from-applied (so a source with 80 applies and
 * 1 onsite reads weaker than a source with 4 applies and 2 onsites). */
type FunnelStage = { stage: string; count: number; rate_from_applied: number | null };
type FunnelRow = { source: string; total: number; stages: FunnelStage[] };

function SourceFunnelPanel() {
  const [rows, setRows] = useState<FunnelRow[] | null>(null);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    api
      .cached<FunnelRow[]>("/api/v1/metrics/funnel-by-source", 60_000)
      .then((r) => setRows(r))
      .catch((e) =>
        setErr(
          e instanceof ApiError
            ? `Funnel load failed (HTTP ${e.status}).`
            : "Funnel load failed.",
        ),
      );
  }, []);

  if (err) {
    return <p className="text-sm text-corp-danger">{err}</p>;
  }
  if (rows === null) {
    return <p className="text-sm text-corp-muted">Loading…</p>;
  }
  // Filter out sources that never reached `applied` — they clutter the
  // table without adding signal (those are jobs you tracked but didn't
  // actually apply to).
  const nonZero = rows.filter((r) => r.stages[0]?.count > 0);
  if (nonZero.length === 0) {
    return (
      <p className="text-sm text-corp-muted">
        No applications yet — funnel populates once you mark a job as applied.
      </p>
    );
  }
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead>
          <tr className="text-left text-[11px] uppercase tracking-wider text-corp-muted border-b border-corp-border">
            <th className="py-2 pr-4">Source</th>
            <th className="py-2 px-2 text-right">Tracked</th>
            {nonZero[0].stages.map((s) => (
              <th key={s.stage} className="py-2 px-2 text-right">
                {s.stage.replace(/_/g, " ")}
              </th>
            ))}
            <th className="py-2 pl-2 text-right">→ offer</th>
          </tr>
        </thead>
        <tbody>
          {nonZero.map((r) => {
            const offerRate =
              r.stages.find((s) => s.stage === "offer")?.rate_from_applied ?? null;
            return (
              <tr key={r.source} className="border-b border-corp-border/50">
                <td className="py-1.5 pr-4 truncate max-w-[180px]" title={r.source}>
                  {r.source}
                </td>
                <td className="py-1.5 px-2 text-right text-corp-muted tabular-nums">
                  {r.total}
                </td>
                {r.stages.map((s) => (
                  <td
                    key={s.stage}
                    className="py-1.5 px-2 text-right tabular-nums"
                    title={
                      s.rate_from_applied !== null
                        ? `${s.rate_from_applied}% of applied`
                        : undefined
                    }
                  >
                    {s.count}
                    {s.rate_from_applied !== null && s.stage !== "applied" ? (
                      <span className="ml-1 text-[10px] text-corp-muted">
                        ({s.rate_from_applied}%)
                      </span>
                    ) : null}
                  </td>
                ))}
                <td
                  className={`py-1.5 pl-2 text-right tabular-nums ${
                    offerRate != null && offerRate >= 10
                      ? "text-emerald-300"
                      : offerRate != null && offerRate > 0
                        ? "text-corp-accent"
                        : "text-corp-muted"
                  }`}
                >
                  {offerRate !== null ? `${offerRate}%` : "—"}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <p className="text-[11px] text-corp-muted mt-2">
        Rate-from-applied per stage in parentheses. Source “(unknown)” means
        the job didn't have a source_platform set — fill that in on the
        tracker for cleaner attribution.
      </p>
    </div>
  );
}


type StrategyLatest = {
  computed_at: string | null;
  result: StrategyResult | null;
};

function StrategyPanel() {
  const [result, setResult] = useState<StrategyResult | null>(null);
  const [computedAt, setComputedAt] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  // Show the last stored briefing on load — runs are queued now, so the
  // result outlives the request (and the page).
  useEffect(() => {
    api
      .cached<StrategyLatest>("/api/v1/metrics/strategy/latest", 60_000)
      .then((d) => {
        if (d.result) {
          setResult(d.result);
          setComputedAt(d.computed_at);
        }
      })
      .catch(() => {
        /* non-fatal — panel just starts empty */
      });
  }, []);

  // Set on unmount so run()'s poll loop doesn't outlive the dashboard.
  const stopped = useRef(false);
  useEffect(
    () => () => {
      stopped.current = true;
    },
    [],
  );

  // Queue the run (fast request — the advisor itself executes on the
  // Companion task queue; the old foreground call outlived the Next.js
  // proxy timeout and surfaced as a bodyless 500), then poll the stored
  // result until a briefing newer than what we had appears.
  async function run() {
    setRunning(true);
    setErr(null);
    const prev = computedAt;
    stopped.current = false;
    try {
      await api.post("/api/v1/metrics/strategy");
      const deadline = Date.now() + 5 * 60_000;
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 5000));
        if (stopped.current) return; // left the dashboard — stop polling
        const latest = await api.get<StrategyLatest>(
          "/api/v1/metrics/strategy/latest",
        );
        if (latest.result && latest.computed_at && latest.computed_at !== prev) {
          setResult(latest.result);
          setComputedAt(latest.computed_at);
          return;
        }
      }
      setErr(
        "Still running (queued behind other Companion tasks?) — check the " +
          "Activity page; the briefing will appear here once it finishes.",
      );
    } catch (e) {
      setErr(
        e instanceof ApiError
          ? `Strategy failed (HTTP ${e.status}).`
          : "Strategy failed.",
      );
    } finally {
      setRunning(false);
    }
  }

  async function snapshot() {
    setErr(null);
    try {
      await api.post("/api/v1/metrics/snapshot");
    } catch (e) {
      setErr(e instanceof ApiError ? `HTTP ${e.status}` : "Snapshot failed.");
    }
  }

  return (
    <section className="jsp-card p-5 mt-4">
      <div className="flex items-start justify-between gap-3 flex-wrap">
        <div>
          <h2 className="text-sm uppercase tracking-wider text-corp-muted">
            Strategy advisor
          </h2>
          <p className="text-xs text-corp-muted mt-1">
            Reads your pipeline snapshot + recent snapshot history and tells you
            where to push, where to stop bleeding time, and what to watch.
          </p>
        </div>
        <div className="flex gap-2">
          <button
            type="button"
            className="jsp-btn-ghost text-xs"
            onClick={snapshot}
          >
            Save snapshot
          </button>
          <button
            type="button"
            className="jsp-btn-primary"
            onClick={run}
            disabled={running}
          >
            {running ? "Thinking..." : "Advise me"}
          </button>
        </div>
      </div>
      {err ? <div className="text-xs text-corp-danger mt-2">{err}</div> : null}
      {result ? (
        <div className="mt-3 space-y-3">
          {computedAt ? (
            <div className="text-[10px] uppercase tracking-wider text-corp-muted">
              Briefing from {new Date(computedAt).toLocaleString()}
            </div>
          ) : null}
          {result.warning ? (
            <div className="text-xs text-corp-accent2 bg-corp-accent2/10 border border-corp-accent2/40 p-2 rounded">
              ⚠ {result.warning}
            </div>
          ) : null}
          <p className="text-sm font-medium">{result.headline}</p>
          <div className="grid grid-cols-2 gap-4 text-sm">
            {result.working_well.length ? (
              <StratBullets label="Working well" items={result.working_well} tone="good" />
            ) : null}
            {result.struggling.length ? (
              <StratBullets label="Struggling" items={result.struggling} tone="warn" />
            ) : null}
            {result.next_actions.length ? (
              <StratBullets
                label="Next actions"
                items={result.next_actions}
              />
            ) : null}
            {result.risks.length ? (
              <StratBullets label="Risks" items={result.risks} tone="danger" />
            ) : null}
          </div>
        </div>
      ) : null}
    </section>
  );
}

function StratBullets({
  label,
  items,
  tone,
}: {
  label: string;
  items: string[];
  tone?: "good" | "warn" | "danger";
}) {
  const toneClass =
    tone === "good"
      ? "text-emerald-300"
      : tone === "warn"
        ? "text-corp-accent2"
        : tone === "danger"
          ? "text-corp-danger"
          : "text-corp-muted";
  return (
    <div>
      <div className={`text-[10px] uppercase tracking-wider mb-1 ${toneClass}`}>
        {label}
      </div>
      <ul className="list-disc list-inside space-y-0.5">
        {items.map((it, i) => (
          <li key={i}>{it}</li>
        ))}
      </ul>
    </div>
  );
}

// ---------- lifetime pipeline (from the job status history) ------------------

type LifetimeStats = {
  funnel: Array<{ stage: string; label: string; count: number; pct_of_applied: number | null; pct_of_tracked: number | null }>;
  totals: Record<string, number>;
  rates: Record<string, number | null>;
  applied_outcomes: Record<string, number>;
  lost_by_stage: Array<{ stage: string; label: string; count: number }>;
  never_interested: Record<string, number>;
  interested_not_applied: Record<string, number>;
  closures: Record<string, number>;
  timing_days: Record<string, number | null>;
  weekly_applied: Array<{ week_start: string; count: number }>;
  auto_apply: Record<string, number>;
  reconstructed_rows: number;
  interview_rounds: number;
};

const OUTCOME_LABEL: Record<string, string> = {
  active: "Still in play",
  offer: "Offer on the table",
  won: "Won",
  lost: "Lost (rejected)",
  ghosted: "Ghosted",
  withdrawn: "Withdrawn",
  archived: "Archived",
  not_interested: "Not interested",
  other: "Other",
};
const NEVER_LABEL: Record<string, string> = {
  waiting_review: "Still waiting for review",
  reviewed: "Reviewed / watching",
  still_open: "Still interested / in progress",
  awaiting_human: "Awaiting human",
  not_interested_you: "Not interested — you",
  not_interested_auto_apply: "Not interested — auto-apply",
  not_interested_jev: "Not interested — Jev NO-GO",
  archived_auto: "Archived automatically",
  archived_you: "Archived by you",
  other: "Other",
};
const CLOSURE_LABEL: Record<string, string> = {
  archived_auto: "Archived automatically",
  archived_you: "Archived by you",
  ghosted_auto: "Ghosted (auto, 90 days silent)",
  ghosted_you: "Ghosted (marked by you)",
  not_interested_auto_apply: "Not interested — auto-apply",
  not_interested_jev: "Not interested — Jev NO-GO",
  not_interested_you: "Not interested — you",
  lost: "Lost",
  withdrawn: "Withdrawn",
};

function Bars({
  rows,
  total,
  emptyText = "Nothing here yet.",
}: {
  rows: Array<{ key: string; label: string; count: number }>;
  total?: number;
  emptyText?: string;
}) {
  const shown = rows.filter((r) => r.count > 0);
  if (!shown.length) return <p className="text-sm text-corp-muted">{emptyText}</p>;
  const max = Math.max(...shown.map((r) => r.count), 1);
  return (
    <div className="space-y-1">
      {shown.map((r) => (
        <div key={r.key} className="flex items-center gap-2 text-xs">
          <div className="w-44 shrink-0 truncate text-corp-muted" title={r.label}>
            {r.label}
          </div>
          <div className="flex-1 bg-corp-surface2 rounded h-5 overflow-hidden border border-corp-border relative">
            <div className="h-full bg-corp-accent/40" style={{ width: `${Math.max(3, Math.round((r.count / max) * 100))}%` }} />
            <span className="absolute inset-0 flex items-center px-2 tabular-nums">
              {r.count}
              {total ? <span className="text-corp-muted ml-1">({Math.round((r.count / total) * 100)}%)</span> : null}
            </span>
          </div>
        </div>
      ))}
    </div>
  );
}

function fromRecord(rec: Record<string, number>, labels: Record<string, string>) {
  return Object.entries(rec).map(([key, count]) => ({ key, label: labels[key] ?? key, count }));
}

function LifetimePanel() {
  const [s, setS] = useState<LifetimeStats | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    api
      .cached<LifetimeStats>("/api/v1/metrics/pipeline-history", 60_000)
      .then(setS)
      .catch((e) => setErr(e instanceof ApiError ? e.info.message : "Couldn't load the lifetime stats."));
  }, []);
  if (err) return <p className="text-sm text-corp-danger">{err}</p>;
  if (!s) return <p className="text-sm text-corp-muted">Consulting the permanent record…</p>;
  const t = s.totals;
  const applied = t.applied ?? 0;
  const lostTotal = (s.applied_outcomes.lost ?? 0) + (s.applied_outcomes.ghosted ?? 0);
  const neverApplied = (t.tracked ?? 0) - applied;
  const pct = (v: number | null | undefined) => (v == null ? "—" : `${v}%`);
  const days = (v: number | null | undefined) => (v == null ? "—" : `${v} d`);
  const maxWeek = Math.max(...s.weekly_applied.map((w) => w.count), 1);
  const aa = s.auto_apply;
  const aaTotal = Object.values(aa).reduce((a, b) => a + b, 0);

  return (
    <div className="space-y-4">
      <section className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
        <Kpi label="Applied — all time" value={applied} sub={`of ${t.tracked ?? 0} jobs tracked`} />
        <Kpi label="Got a response" value={t.responded ?? 0} sub={`${pct(s.rates.response)} of applications`} />
        <Kpi label="Interviewed" value={t.interviewing ?? 0} sub={`${pct(s.rates.interview)} · ${s.interview_rounds} rounds`} />
        <Kpi
          label="Offers"
          value={t.offer ?? 0}
          sub={`${pct(s.rates.interview_to_offer)} of interviews`}
          tone={(t.offer ?? 0) > 0 ? "good" : undefined}
        />
        <Kpi label="Lost or ghosted" value={lostTotal} sub={`${s.applied_outcomes.ghosted ?? 0} ghosted`} />
        <Kpi label="Never applied" value={neverApplied} sub={`${t.tracked ? Math.round((neverApplied / t.tracked) * 100) : 0}% of tracked`} />
      </section>

      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <section className="jsp-card p-5">
          <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-1">Furthest stage reached — all time</h2>
          <p className="text-[11px] text-corp-muted mb-3">
            Every stage a job ever reached counts, even if it was later lost or archived. % of applications.
          </p>
          <Bars
            rows={s.funnel.map((f) => ({
              key: f.stage,
              label: f.pct_of_applied != null && f.stage !== "applied" ? `${f.label} (${f.pct_of_applied}%)` : f.label,
              count: f.count,
            }))}
          />
        </section>

        <section className="jsp-card p-5">
          <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-1">What became of your applications</h2>
          <p className="text-[11px] text-corp-muted mb-3">Where the {applied} applications are now.</p>
          <Bars rows={fromRecord(s.applied_outcomes, OUTCOME_LABEL)} total={applied} />
          <h3 className="text-xs uppercase tracking-wider text-corp-muted mt-4 mb-2">
            Lost or ghosted — furthest stage reached first
          </h3>
          <Bars
            rows={s.lost_by_stage.map((x) => ({ key: x.stage, label: `after ${x.label.toLowerCase()}`, count: x.count }))}
            total={lostTotal}
            emptyText="No losses recorded. Statistically suspicious, but congratulations."
          />
        </section>

        <section className="jsp-card p-5">
          <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-1">Jobs that never got an application</h2>
          <h3 className="text-xs uppercase tracking-wider text-corp-muted mt-3 mb-2">
            Never reached “interested” ({Object.values(s.never_interested).reduce((a, b) => a + b, 0)})
          </h3>
          <Bars rows={fromRecord(s.never_interested, NEVER_LABEL)} />
          <h3 className="text-xs uppercase tracking-wider text-corp-muted mt-4 mb-2">
            Interested, but no application ({Object.values(s.interested_not_applied).reduce((a, b) => a + b, 0)})
            {s.rates.interested_to_applied != null ? ` · ${s.rates.interested_to_applied}% of interested jobs were applied to` : ""}
          </h3>
          <Bars rows={fromRecord(s.interested_not_applied, NEVER_LABEL)} />
        </section>

        <section className="jsp-card p-5">
          <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-3">How jobs were closed</h2>
          <Bars rows={fromRecord(s.closures, CLOSURE_LABEL)} />
          <div className="grid grid-cols-3 gap-2 mt-4 text-center">
            <div className="jsp-card p-2">
              <div className="text-[10px] uppercase text-corp-muted">To first response</div>
              <div className="text-lg tabular-nums">{days(s.timing_days.to_first_response)}</div>
            </div>
            <div className="jsp-card p-2">
              <div className="text-[10px] uppercase text-corp-muted">To interview</div>
              <div className="text-lg tabular-nums">{days(s.timing_days.to_interview)}</div>
            </div>
            <div className="jsp-card p-2">
              <div className="text-[10px] uppercase text-corp-muted">To rejection</div>
              <div className="text-lg tabular-nums">{days(s.timing_days.to_rejection)}</div>
            </div>
          </div>
          <p className="text-[10px] text-corp-muted mt-1">Medians, counted from the application date.</p>
        </section>

        <section className="jsp-card p-5 md:col-span-2">
          <h2 className="text-sm uppercase tracking-wider text-corp-muted mb-3">Applications per week — last 12 weeks</h2>
          <div className="flex items-end gap-1 h-28">
            {s.weekly_applied.map((w) => (
              <div key={w.week_start} className="flex-1 flex flex-col items-center justify-end h-full" title={`Week of ${w.week_start}: ${w.count}`}>
                <span className="text-[10px] tabular-nums text-corp-muted">{w.count || ""}</span>
                <div className="w-full bg-corp-accent/60 rounded-t" style={{ height: `${Math.max(2, (w.count / maxWeek) * 85)}%` }} />
              </div>
            ))}
          </div>
          <div className="flex justify-between text-[10px] text-corp-muted mt-1">
            <span>{s.weekly_applied[0]?.week_start}</span>
            <span>this week</span>
          </div>
          {aaTotal ? (
            <p className="text-xs text-corp-muted mt-3">
              Auto-apply: {aa.submitted ?? 0} submitted · {aa.needs_human ?? 0} handed to you · {aa.not_interested ?? 0}{" "}
              marked not interested · {aa.failed ?? 0} failed · {(aa.queued ?? 0) + (aa.running ?? 0) + (aa.awaiting_user ?? 0)} in
              the apply queue
            </p>
          ) : null}
          {s.reconstructed_rows ? (
            <p className="text-[10px] text-corp-muted mt-2">
              History before this update was reconstructed from the activity log ({s.reconstructed_rows} entries); it&apos;s
              recorded exactly from now on.
            </p>
          ) : null}
        </section>
      </div>
    </div>
  );
}
