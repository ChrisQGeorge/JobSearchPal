"use client";

// Workflow — the job pipeline, automated end to end once you trust it:
// import → add to tracker → Jev score → triage → documents → auto-apply →
// question audit. Every step has its own switch. Event-driven: new leads,
// finished scores, interested jobs, finished documents and parked
// questions each trigger the next step (lead sources keep their timers).
// Backend: app/skills/workflow.py, /api/v1/workflow.

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { PageShell } from "@/components/PageShell";
import { api, ApiError } from "@/lib/api";
import { KeywordFilters, type KeywordFilter } from "../leads/_panels/KeywordFilters";
import { TriageRules, type Rule } from "./_TriageRules";

type Config = {
  enabled: boolean;
  promote: { enabled: boolean; use_filters: boolean; dedupe: boolean; applied_before: "skip" | "dismiss" | "add"; max_per_cycle: number };
  triage: { enabled: boolean; rules: Rule[] };
  tailor: { enabled: boolean; doc_types: string[]; scope: "all" | "top"; n: number; min_score: number; max_per_cycle: number };
  apply: {
    enabled: boolean; require_docs: string[]; scope: "all" | "top"; n: number; min_score: number;
    auto_submit: boolean; instructions: string; max_per_cycle: number;
  };
  audit: { enabled: boolean };
};
type HistoryEntry = { at: string; trigger: string; dry_run?: boolean; steps: Record<string, unknown> };
type View = {
  config: Config;
  state: { last_run_at?: string; history?: HistoryEntry[] };
  condition_types: Record<string, string>;
  running: boolean;
  counts: Record<string, number> & { sources: { total: number; enabled: number } };
};
type Source = {
  id: number; kind: string; slug_or_url: string; label: string | null; enabled: boolean;
  poll_interval_hours: number; last_polled_at: string | null; last_error: string | null; new_lead_count?: number | null;
};

const when = (iso?: string | null) => (iso ? new Date(iso).toLocaleString() : "never");
const num = "jsp-input text-xs py-1";

function Step({
  n, title, on, onToggle, badge, children, fixed,
}: {
  n: number; title: string; on?: boolean; onToggle?: (v: boolean) => void; badge?: React.ReactNode;
  children: React.ReactNode; fixed?: string;
}) {
  return (
    <section className={`jsp-card p-4 space-y-3 ${on === false ? "opacity-70" : ""}`}>
      <div className="flex flex-wrap items-center gap-3">
        <span className="w-7 h-7 rounded-full border border-corp-accent/60 text-corp-accent flex items-center justify-center text-sm font-semibold">
          {n}
        </span>
        <h2 className="text-sm font-semibold">{title}</h2>
        {badge}
        <span className="ml-auto">
          {onToggle ? (
            <label className="flex items-center gap-1.5 text-xs">
              <input type="checkbox" checked={!!on} onChange={(e) => onToggle(e.target.checked)} />
              Step on
            </label>
          ) : (
            <span className="text-[11px] text-corp-muted">{fixed}</span>
          )}
        </span>
      </div>
      {children}
    </section>
  );
}

function Count({ v, label }: { v: number | undefined; label: string }) {
  return (
    <span className="text-[11px] px-2 py-0.5 rounded-full border border-corp-border bg-corp-surface2">
      <span className="text-corp-text tabular-nums">{v ?? 0}</span> <span className="text-corp-muted">{label}</span>
    </span>
  );
}

function Summary({ steps }: { steps: Record<string, unknown> }) {
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-0.5 text-[11px]">
      {Object.entries(steps).map(([k, v]) => {
        const o = (v ?? {}) as Record<string, unknown>;
        const parts = Array.isArray(v)
          ? [`${v.length} audited`]
          : Object.entries(o)
              .filter(([kk, vv]) => !["preview", "by_rule", "undo_ops"].includes(kk) && (typeof vv === "number" || typeof vv === "string"))
              .map(([kk, vv]) => `${kk.replace(/_/g, " ")} ${vv}`);
        return (
          <span key={k}>
            <span className="text-corp-muted">{k}:</span> {parts.join(" · ") || "—"}
          </span>
        );
      })}
    </div>
  );
}

export default function WorkflowPage() {
  const [view, setView] = useState<View | null>(null);
  const [cfg, setCfg] = useState<Config | null>(null);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [sources, setSources] = useState<Source[]>([]);
  const [filters, setFilters] = useState<KeywordFilter[]>([]);
  const [filtersDirty, setFiltersDirty] = useState(0);
  const [niConditions, setNiConditions] = useState("");
  const [niDirty, setNiDirty] = useState(false);
  const [preview, setPreview] = useState<HistoryEntry | null>(null);

  const load = useCallback(async () => {
    const v = await api.get<View>("/api/v1/workflow");
    setView(v);
    setCfg((cur) => (cur && dirty ? cur : v.config));
  }, [dirty]);

  useEffect(() => {
    load().catch((e) => setMsg(e instanceof ApiError ? e.info.message : "Couldn't load the workflow."));
    api.get<Source[]>("/api/v1/job-sources").then(setSources).catch(() => {});
    api.get<{ filters: KeywordFilter[] }>("/api/v1/job-leads/filters").then((o) => setFilters(o.filters)).catch(() => {});
    api.get<{ not_interested_conditions: string }>("/api/v1/autoapply/settings")
      .then((s) => setNiConditions(s.not_interested_conditions || ""))
      .catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Keyword filters save themselves shortly after an edit (as on Job Leads).
  useEffect(() => {
    if (!filtersDirty) return;
    const t = setTimeout(() => {
      api.put<{ filters: KeywordFilter[] }>("/api/v1/job-leads/filters", { filters })
        .then((out) => setFilters((cur) => cur.map((f, i) => ({ ...f, id: f.id ?? out.filters[i]?.id }))))
        .then(() => load())
        .catch(() => setMsg("Couldn't save the lead filters."));
    }, 600);
    return () => clearTimeout(t);
  }, [filtersDirty, filters, load]);

  const set = <K extends keyof Config>(k: K, v: Config[K]) => {
    setCfg((c) => (c ? { ...c, [k]: v } : c));
    setDirty(true);
    setMsg(null);
  };

  async function save(next?: Config) {
    const body = next ?? cfg;
    if (!body) return;
    setBusy("save");
    try {
      const v = await api.put<View>("/api/v1/workflow", { config: body });
      setView(v);
      setCfg(v.config);
      setDirty(false);
      if (niDirty) {
        await api.put("/api/v1/autoapply/settings", { not_interested_conditions: niConditions });
        setNiDirty(false);
      }
      setMsg("Saved.");
    } catch (e) {
      setMsg(e instanceof ApiError ? e.info.message : "Save failed.");
    } finally {
      setBusy(null);
    }
  }

  async function run(steps: string[] | null, dry: boolean) {
    if (dirty || niDirty) await save();
    setBusy(dry ? "preview" : steps ? steps.join(",") : "run");
    setMsg(null);
    try {
      const out = await api.post<HistoryEntry>("/api/v1/workflow/run", { steps, dry_run: dry });
      if (dry) setPreview(out);
      else setMsg("Done — see the latest run below.");
      await load();
    } catch (e) {
      setMsg(e instanceof ApiError ? e.info.message : "Run failed.");
    } finally {
      setBusy(null);
    }
  }

  async function patchSource(s: Source, p: Partial<Source>) {
    setSources((cur) => cur.map((x) => (x.id === s.id ? { ...x, ...p } : x)));
    try {
      await api.put(`/api/v1/job-sources/${s.id}`, p);
    } catch {
      setMsg("Couldn't update the source.");
    }
  }

  async function pollNow(s: Source) {
    setBusy(`poll${s.id}`);
    try {
      await api.post(`/api/v1/job-sources/${s.id}/poll`);
      setSources(await api.get<Source[]>("/api/v1/job-sources"));
      await load();
    } catch (e) {
      setMsg(e instanceof ApiError ? e.info.message : "Poll failed.");
    } finally {
      setBusy(null);
    }
  }

  async function auditNow() {
    setBusy("audit");
    try {
      const out = await api.post<{ audited: unknown[] }>("/api/v1/workflow/audit");
      setMsg(`Audited ${out.audited.length} question(s).`);
      await load();
    } catch (e) {
      setMsg(e instanceof ApiError ? e.info.message : "Audit failed.");
    } finally {
      setBusy(null);
    }
  }

  if (!view || !cfg) {
    return (
      <PageShell title="Workflow">
        <p className="text-sm text-corp-muted">{msg ?? "Unrolling the org chart…"}</p>
      </PageShell>
    );
  }
  const c = view.counts;
  const history = view.state.history ?? [];
  const docLabel = (d: string) => (d === "cover_letter" ? "cover letter" : d);
  const docBoxes = (vals: string[], onChange: (v: string[]) => void) =>
    ["resume", "cover_letter"].map((d) => (
      <label key={d} className="flex items-center gap-1">
        <input type="checkbox" checked={vals.includes(d)}
          onChange={(e) => onChange(e.target.checked ? [...vals, d] : vals.filter((x) => x !== d))} />
        {docLabel(d)}
      </label>
    ));
  const scopeRow = (s: { scope: "all" | "top"; n: number; min_score: number }, onChange: (p: Partial<typeof s>) => void, noun: string) => (
    <div className="flex flex-wrap items-center gap-2 text-xs">
      <span>Which interested jobs:</span>
      <select className={`${num} w-auto`} value={s.scope} onChange={(e) => onChange({ scope: e.target.value as "all" | "top" })}>
        <option value="all">all of them</option>
        <option value="top">only the top</option>
      </select>
      {s.scope === "top" ? (
        <>
          <input type="number" min={1} max={500} className={num} style={{ width: "4.5rem" }} value={s.n}
            onChange={(e) => onChange({ n: Number(e.target.value) || 1 })} />
          <span className="text-corp-muted">by Jev score</span>
        </>
      ) : null}
      <span className="ml-2">with a score of at least</span>
      <input type="number" min={0} max={100} className={num} style={{ width: "4.5rem" }} value={s.min_score}
        onChange={(e) => onChange({ min_score: Number(e.target.value) || 0 })} />
      <span className="text-corp-muted">(0 = any) {noun}</span>
    </div>
  );

  return (
    <PageShell title="Workflow">
      <div className="space-y-4 max-w-5xl">
        <section className="jsp-card p-4 space-y-3">
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-2 text-sm font-semibold">
              <input
                type="checkbox"
                checked={cfg.enabled}
                onChange={(e) => {
                  const next = { ...cfg, enabled: e.target.checked };
                  setCfg(next);
                  void save(next);
                }}
              />
              Run the workflow automatically
            </label>
            <span className="text-xs text-corp-muted">
              last activity {when(view.state.last_run_at)}
              {view.running ? <span className="text-corp-accent"> · running now</span> : null}
            </span>
            <span className="ml-auto flex gap-2">
              <button type="button" className="jsp-btn-ghost text-xs" disabled={!!busy} onClick={() => run(null, true)}>
                {busy === "preview" ? "Previewing…" : "Preview"}
              </button>
              <button type="button" className="jsp-btn-primary text-xs" disabled={!!busy} onClick={() => run(null, false)}>
                {busy === "run" ? "Running…" : "Run every step now"}
              </button>
            </span>
          </div>
          <p className="text-[11px] text-corp-muted">
            No timer of its own: each event sets off the next step. New leads from a source&apos;s poll →
            added to the tracker → Jev scores them → once that batch is scored, triage → a job that becomes
            interested (by a rule or by you) gets its documents → when they&apos;re done it goes to auto-apply →
            a question the agent parks goes to the auditor. Only lead import runs on a schedule, set per source.
            Turning the workflow on (or saving) catches up on everything already waiting. Preview shows what
            running every step now would do, without changing anything. Status changes made here are marked
            &ldquo;workflow&rdquo; in each job&apos;s history and can be undone from the Job Tracker like any bulk change.
          </p>
          {dirty || niDirty ? (
            <div className="flex items-center gap-2">
              <button type="button" className="jsp-btn-primary text-xs" disabled={!!busy} onClick={() => save()}>
                {busy === "save" ? "Saving…" : "Save changes"}
              </button>
              <span className="text-[11px] text-corp-accent2">Unsaved changes.</span>
            </div>
          ) : null}
          {msg ? <p className="text-xs text-corp-muted">{msg}</p> : null}
        </section>

        {preview ? (
          <section className="jsp-card p-4 space-y-2 border-corp-accent/50">
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold">Preview: what a run would do now</h2>
              <button type="button" className="jsp-btn-ghost text-xs ml-auto" onClick={() => setPreview(null)}>Close</button>
            </div>
            <Summary steps={preview.steps} />
            {(() => {
              const t = (preview.steps.triage ?? {}) as { preview?: Array<{ id: number; title: string; score: number; action: string; rule: string }> };
              return t.preview?.length ? (
                <div className="max-h-72 overflow-auto">
                  <table className="w-full text-xs">
                    <thead>
                      <tr className="text-left text-[11px] uppercase tracking-wider text-corp-muted border-b border-corp-border">
                        <th className="py-1 pr-2">Job</th><th className="py-1 pr-2">Score</th><th className="py-1 pr-2">→</th><th className="py-1">Rule</th>
                      </tr>
                    </thead>
                    <tbody>
                      {t.preview.map((p) => (
                        <tr key={p.id} className="border-b border-corp-border/40">
                          <td className="py-1 pr-2"><Link className="hover:underline" href={`/jobs/${p.id}`}>{p.title}</Link></td>
                          <td className="py-1 pr-2 tabular-nums">{p.score}</td>
                          <td className={`py-1 pr-2 ${p.action === "interested" ? "text-corp-ok" : "text-corp-danger"}`}>
                            {p.action.replace("_", " ")}
                          </td>
                          <td className="py-1 text-corp-muted">{p.rule}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : null;
            })()}
          </section>
        ) : null}

        <Step n={1} title="Import leads (starts the chain)" fixed="each source polls on its own timer"
          badge={<Count v={c.sources?.enabled} label={`of ${c.sources?.total ?? 0} sources on`} />}>
          {sources.length ? (
            <div className="divide-y divide-corp-border/50">
              {sources.map((s) => (
                <div key={s.id} className="py-1.5 flex flex-wrap items-center gap-3 text-xs">
                  <label className="flex items-center gap-1.5 min-w-[14rem]">
                    <input type="checkbox" checked={s.enabled} onChange={(e) => patchSource(s, { enabled: e.target.checked })} />
                    <span className="font-medium">{s.label || s.slug_or_url}</span>
                    <span className="text-corp-muted">({s.kind})</span>
                  </label>
                  <span className="flex items-center gap-1 text-corp-muted">
                    every
                    <input type="number" min={1} max={720} className={num} style={{ width: "4.5rem" }} defaultValue={s.poll_interval_hours}
                      onBlur={(e) => {
                        const v = Math.max(1, Math.min(720, Number(e.target.value) || s.poll_interval_hours));
                        if (v !== s.poll_interval_hours) void patchSource(s, { poll_interval_hours: v });
                      }} />
                    h · last {when(s.last_polled_at)}
                  </span>
                  {s.last_error ? <span className="text-corp-danger truncate max-w-xs" title={s.last_error}>error: {s.last_error}</span> : null}
                  <button type="button" className="jsp-btn-ghost text-xs ml-auto" disabled={!!busy} onClick={() => pollNow(s)}>
                    {busy === `poll${s.id}` ? "Polling…" : "Poll now"}
                  </button>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-xs text-corp-muted">No sources yet.</p>
          )}
          <p className="text-[11px] text-corp-muted">
            Add or edit sources (searches, boards, Bright Data runs) on <Link className="text-corp-accent hover:underline" href="/leads">Job Leads</Link>.
          </p>
        </Step>

        <Step n={2} title="New leads that pass your filters → tracker" on={cfg.promote.enabled}
          onToggle={(v) => set("promote", { ...cfg.promote, enabled: v })}
          badge={<Count v={c.leads_ready} label="leads ready to add" />}>
          <div className="flex flex-wrap items-center gap-4 text-xs">
            <label className="flex items-center gap-1.5">
              <input type="checkbox" checked={cfg.promote.use_filters}
                onChange={(e) => set("promote", { ...cfg.promote, use_filters: e.target.checked })} />
              Apply the lead filters below (include / exclude)
            </label>
            <label className="flex items-center gap-1.5">
              <input type="checkbox" checked={cfg.promote.dedupe}
                onChange={(e) => set("promote", { ...cfg.promote, dedupe: e.target.checked })} />
              One per title + company (dismiss the duplicates)
            </label>
            <label className="flex items-center gap-1.5">
              Leads I&apos;ve applied to before:
              <select className={`${num} w-auto`} value={cfg.promote.applied_before}
                onChange={(e) => set("promote", { ...cfg.promote, applied_before: e.target.value as Config["promote"]["applied_before"] })}>
                <option value="skip">leave them in Job Leads</option>
                <option value="dismiss">dismiss them</option>
                <option value="add">add them anyway</option>
              </select>
            </label>
            <label className="flex items-center gap-1.5">
              At most
              <input type="number" min={1} max={500} className={num} style={{ width: "4.5rem" }} value={cfg.promote.max_per_cycle}
                onChange={(e) => set("promote", { ...cfg.promote, max_per_cycle: Number(e.target.value) || 1 })} />
              at a time
            </label>
          </div>
          <details>
            <summary className="text-xs cursor-pointer text-corp-accent">Lead filters ({filters.length}): saved as you edit, shared with Job Leads</summary>
            <div className="mt-2">
              <KeywordFilters
                filters={filters}
                counts={{}}
                searchText=""
                onChange={(next) => {
                  setFilters(next);
                  setFiltersDirty((n) => n + 1);
                }}
              />
            </div>
          </details>
        </Step>

        <Step n={3} title="Jev scores every new job" fixed="always on"
          badge={<Count v={c.scoring} label="fetching / scoring" />}>
          <p className="text-xs text-corp-muted">
            Added jobs are fetched and scored by Jev automatically (company research and interview prep start when a
            job becomes interested). Hard blockers, minimum scores and Jev&apos;s own auto not-interested live on{" "}
            <Link className="text-corp-accent hover:underline" href="/settings">Settings → Jev scoring</Link>.
          </p>
        </Step>

        <Step n={4} title="Batch scored → triage" on={cfg.triage.enabled}
          onToggle={(v) => set("triage", { ...cfg.triage, enabled: v })}
          badge={<Count v={c.to_review} label="waiting for review" />}>
          <p className="text-[11px] text-corp-muted">
            Applies to Jev-scored jobs that are still &ldquo;to review&rdquo;. Rules run top to bottom and a job takes
            the first rule it matches; jobs no rule matches stay waiting for your review. Triage runs once each batch
            of new jobs has finished scoring, and &ldquo;only the top N&rdquo; picks the N best Jev scores among the
            waiting jobs the rule matches at that moment (so N per batch, not N ever).
            Use Preview to check before turning the workflow on.
          </p>
          <TriageRules rules={cfg.triage.rules} types={view.condition_types}
            onChange={(rules) => set("triage", { ...cfg.triage, rules })} />
          <div className="flex gap-2">
            <button type="button" className="jsp-btn-ghost text-xs" disabled={!!busy} onClick={() => run(["triage"], true)}>Preview triage</button>
            <button type="button" className="jsp-btn-ghost text-xs" disabled={!!busy} onClick={() => run(["triage"], false)}>
              {busy === "triage" ? "Triaging…" : "Triage now"}
            </button>
          </div>
        </Step>

        <Step n={5} title="Job becomes interested → tailor documents" on={cfg.tailor.enabled}
          onToggle={(v) => set("tailor", { ...cfg.tailor, enabled: v })}
          badge={<Count v={c.interested} label="interested" />}>
          <div className="flex flex-wrap items-center gap-4 text-xs">
            <span>Write:</span>
            {docBoxes(cfg.tailor.doc_types, (v) => set("tailor", { ...cfg.tailor, doc_types: v }))}
            <label className="flex items-center gap-1.5">
              At most
              <input type="number" min={1} max={200} className={num} style={{ width: "4.5rem" }} value={cfg.tailor.max_per_cycle}
                onChange={(e) => set("tailor", { ...cfg.tailor, max_per_cycle: Number(e.target.value) || 1 })} />
              documents at a time
            </label>
          </div>
          {scopeRow(cfg.tailor, (p) => set("tailor", { ...cfg.tailor, ...p }), "")}
          <p className="text-[11px] text-corp-muted">
            &ldquo;Top N&rdquo; means the N highest-scoring interested jobs overall: they get documents, the rest
            don&apos;t. Jobs that already have a document of that type are skipped, and a draft that failed is left
            for you rather than retried.
          </p>
        </Step>

        <Step n={6} title="Documents ready → auto-apply" on={cfg.apply.enabled}
          onToggle={(v) => set("apply", { ...cfg.apply, enabled: v })}
          badge={<><Count v={c.apply_queue} label="in the apply queue" /><Count v={c.applying} label="applying" /></>}>
          <div className="flex flex-wrap items-center gap-4 text-xs">
            <span>Ready means it has:</span>
            {docBoxes(cfg.apply.require_docs, (v) => set("apply", { ...cfg.apply, require_docs: v }))}
            <label className="flex items-center gap-1.5">
              <input type="checkbox" checked={cfg.apply.auto_submit}
                onChange={(e) => set("apply", { ...cfg.apply, auto_submit: e.target.checked })} />
              Submit without asking me
            </label>
            <label className="flex items-center gap-1.5">
              At most
              <input type="number" min={1} max={200} className={num} style={{ width: "4.5rem" }} value={cfg.apply.max_per_cycle}
                onChange={(e) => set("apply", { ...cfg.apply, max_per_cycle: Number(e.target.value) || 1 })} />
              at a time
            </label>
          </div>
          {scopeRow(cfg.apply, (p) => set("apply", { ...cfg.apply, ...p }), "")}
          <div>
            <label className="jsp-label">Extra instructions for the agent (optional)</label>
            <textarea className="jsp-input text-xs min-h-[44px]" value={cfg.apply.instructions}
              onChange={(e) => set("apply", { ...cfg.apply, instructions: e.target.value })} />
          </div>
          <div>
            <label className="jsp-label">Final check: mark the job not interested if… (one per line)</label>
            <textarea
              className="jsp-input text-xs min-h-[72px]"
              placeholder={["Fail if the job page says onsite or hybrid", "Fail if it requires US citizenship"].join("\n")}
              value={niConditions}
              onChange={(e) => {
                setNiConditions(e.target.value);
                setNiDirty(true);
              }}
            />
            <p className="text-[11px] text-corp-muted mt-1">
              The agent checks these on the real posting and apply pages before filling anything in (the same list as
              on Auto Apply). Each job is tried once; a question or a site problem sends it to awaiting human.
              Verification emails: the agent reads the code or link from your inbox itself when Email automation is set up.
            </p>
          </div>
        </Step>

        <Step n={7} title="Agent parks a question → audit" on={cfg.audit.enabled}
          onToggle={(v) => set("audit", { ...cfg.audit, enabled: v })}
          badge={<Count v={c.awaiting_human} label="waiting for you" />}>
          <p className="text-xs text-corp-muted">
            When auto-apply hands a job to you with a question, an auditor looks for the answer in your saved data
            (profile, work authorization, preferences, standard answers, earlier answers). If it finds every answer,
            it fills in the resolution, marked as automatic, and the job goes back to the end of the apply queue. If not,
            it adds a note on what&apos;s missing and leaves it for you. Site problems (CAPTCHAs, logins) are left for you.
            When you save a resolution yourself, the job is re-queued automatically. The auditor&apos;s prompt is
            editable on Settings → Prompts (&ldquo;Workflow — awaiting-human question auditor&rdquo;).
          </p>
          <div className="flex gap-2">
            <button type="button" className="jsp-btn-ghost text-xs" disabled={!!busy} onClick={auditNow}>
              {busy === "audit" ? "Auditing…" : "Audit waiting questions now"}
            </button>
            <Link className="jsp-btn-ghost text-xs" href="/apply">Open Auto Apply</Link>
          </div>
        </Step>

        <section className="jsp-card p-4 space-y-2">
          <h2 className="text-sm font-semibold">Recent runs</h2>
          {history.length ? (
            <ul className="space-y-2">
              {history.map((h, i) => (
                <li key={i} className="border-b border-corp-border/40 pb-1.5">
                  <div className="text-xs">
                    <span className="text-corp-text">{when(h.at)}</span>{" "}
                    <span className="text-corp-muted">· {h.trigger}</span>
                  </div>
                  <Summary steps={h.steps} />
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-xs text-corp-muted">Nothing has run yet.</p>
          )}
        </section>
      </div>
    </PageShell>
  );
}
