"use client";

// Workflow step 4 — triage rules. Rules run top to bottom; a scored job
// waiting for review takes the first rule it matches. A rule can keep
// only the top / bottom N (by Jev fit score) of the jobs it matches.

export type Condition = {
  type: string;
  value?: number | boolean;
  values?: string[];
  dim?: string;
};

export type Rule = {
  id: string;
  name: string;
  enabled: boolean;
  action: "interested" | "not_interested";
  conditions: Condition[];
  rank: { mode: "top" | "bottom" | null; n: number };
};

const DIMS: Array<[string, string]> = [
  ["skills_fit", "Skills & requirements"],
  ["job_quality", "Job quality"],
  ["location_fit", "Location"],
  ["career_fit", "Career trajectory"],
  ["posting_quality", "Posting credibility"],
];
const REC = ["go", "maybe", "no-go"];
const REMOTE = ["remote", "hybrid", "onsite", "unknown"];

function newCondition(type: string): Condition {
  switch (type) {
    case "score_min":
    case "score_max":
      return { type, value: type === "score_min" ? 70 : 40 };
    case "subscore_min":
    case "subscore_max":
      return { type, dim: "skills_fit", value: 50 };
    case "recommendation":
      return { type, values: ["go"] };
    case "remote_policy":
      return { type, values: ["remote"] };
    case "title_any":
    case "title_none":
      return { type, values: [] };
    default:
      return { type, value: true };
  }
}

const sel = "jsp-input text-xs py-1 w-auto";

function ConditionRow({
  c,
  types,
  onChange,
  onRemove,
}: {
  c: Condition;
  types: Record<string, string>;
  onChange: (c: Condition) => void;
  onRemove: () => void;
}) {
  const multi = (opts: string[]) => (
    <span className="flex flex-wrap gap-2">
      {opts.map((o) => (
        <label key={o} className="flex items-center gap-1">
          <input
            type="checkbox"
            checked={(c.values ?? []).includes(o)}
            onChange={(e) =>
              onChange({
                ...c,
                values: e.target.checked ? [...(c.values ?? []), o] : (c.values ?? []).filter((x) => x !== o),
              })
            }
          />
          {o}
        </label>
      ))}
    </span>
  );
  let editor: React.ReactNode = null;
  if (c.type === "score_min" || c.type === "score_max") {
    editor = (
      <input type="number" min={0} max={100} className={sel} style={{ width: "4.5rem" }}
        value={Number(c.value ?? 0)} onChange={(e) => onChange({ ...c, value: Number(e.target.value) })} />
    );
  } else if (c.type === "subscore_min" || c.type === "subscore_max") {
    editor = (
      <span className="flex items-center gap-1">
        <select className={sel} value={c.dim} onChange={(e) => onChange({ ...c, dim: e.target.value })}>
          {DIMS.map(([k, l]) => (
            <option key={k} value={k}>{l}</option>
          ))}
        </select>
        {c.type === "subscore_min" ? "≥" : "≤"}
        <input type="number" min={0} max={100} className={sel} style={{ width: "4.5rem" }}
          value={Number(c.value ?? 0)} onChange={(e) => onChange({ ...c, value: Number(e.target.value) })} />
      </span>
    );
  } else if (c.type === "recommendation") {
    editor = multi(REC);
  } else if (c.type === "remote_policy") {
    editor = multi(REMOTE);
  } else if (c.type === "title_any" || c.type === "title_none") {
    editor = (
      <input
        className="jsp-input text-xs py-1 flex-1 min-w-[12rem]"
        placeholder="comma-separated words, e.g. senior, lead"
        defaultValue={(c.values ?? []).join(", ")}
        onBlur={(e) => onChange({ ...c, values: e.target.value.split(",").map((s) => s.trim()).filter(Boolean) })}
      />
    );
  } else {
    editor = (
      <select className={sel} value={c.value ? "yes" : "no"} onChange={(e) => onChange({ ...c, value: e.target.value === "yes" })}>
        <option value="yes">yes</option>
        <option value="no">no</option>
      </select>
    );
  }
  return (
    <div className="flex flex-wrap items-center gap-2 text-xs">
      <span className="text-corp-muted">{types[c.type] ?? c.type}</span>
      {editor}
      <button type="button" className="jsp-btn-ghost text-xs text-corp-danger ml-auto" onClick={onRemove} title="Remove condition">
        ✕
      </button>
    </div>
  );
}

export function TriageRules({
  rules,
  types,
  onChange,
}: {
  rules: Rule[];
  types: Record<string, string>;
  onChange: (r: Rule[]) => void;
}) {
  const patch = (i: number, p: Partial<Rule>) => onChange(rules.map((r, j) => (j === i ? { ...r, ...p } : r)));
  const move = (i: number, d: -1 | 1) => {
    const j = i + d;
    if (j < 0 || j >= rules.length) return;
    const next = rules.slice();
    [next[i], next[j]] = [next[j], next[i]];
    onChange(next);
  };
  return (
    <div className="space-y-2">
      {rules.map((r, i) => {
        const empty = !r.conditions.length && !r.rank.mode;
        return (
          <div key={r.id} className={`rounded border p-2 space-y-1.5 ${r.enabled ? "border-corp-border" : "border-corp-border/40 opacity-60"}`}>
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className="text-corp-muted tabular-nums">{i + 1}.</span>
              <input type="checkbox" checked={r.enabled} onChange={(e) => patch(i, { enabled: e.target.checked })} title="Rule on" />
              <input
                className="jsp-input text-xs py-1 w-48"
                placeholder="Rule name"
                value={r.name}
                onChange={(e) => patch(i, { name: e.target.value })}
              />
              <span>→ mark</span>
              <select
                className={sel}
                value={r.action}
                onChange={(e) => patch(i, { action: e.target.value as Rule["action"] })}
              >
                <option value="interested">interested</option>
                <option value="not_interested">not interested</option>
              </select>
              <span className="flex items-center gap-1">
                <select
                  className={sel}
                  value={r.rank.mode ?? ""}
                  onChange={(e) =>
                    patch(i, { rank: { ...r.rank, mode: (e.target.value || null) as Rule["rank"]["mode"] } })
                  }
                >
                  <option value="">every match</option>
                  <option value="top">only the top</option>
                  <option value="bottom">only the bottom</option>
                </select>
                {r.rank.mode ? (
                  <>
                    <input type="number" min={1} max={500} className={sel} style={{ width: "4rem" }}
                      value={r.rank.n} onChange={(e) => patch(i, { rank: { ...r.rank, n: Number(e.target.value) || 1 } })} />
                    <span className="text-corp-muted">by Jev score, per batch</span>
                  </>
                ) : null}
              </span>
              <span className="ml-auto flex gap-1">
                <button type="button" className="jsp-btn-ghost text-xs" onClick={() => move(i, -1)} disabled={i === 0} title="Move up">↑</button>
                <button type="button" className="jsp-btn-ghost text-xs" onClick={() => move(i, 1)} disabled={i === rules.length - 1} title="Move down">↓</button>
                <button type="button" className="jsp-btn-ghost text-xs text-corp-danger"
                  onClick={() => onChange(rules.filter((_, j) => j !== i))}>Delete</button>
              </span>
            </div>
            <div className="pl-6 space-y-1">
              {r.conditions.length ? <div className="text-[11px] text-corp-muted">When all of these are true:</div> : null}
              {r.conditions.map((c, ci) => (
                <ConditionRow
                  key={ci}
                  c={c}
                  types={types}
                  onChange={(nc) => patch(i, { conditions: r.conditions.map((x, k) => (k === ci ? nc : x)) })}
                  onRemove={() => patch(i, { conditions: r.conditions.filter((_, k) => k !== ci) })}
                />
              ))}
              <select
                className={sel}
                value=""
                onChange={(e) => e.target.value && patch(i, { conditions: [...r.conditions, newCondition(e.target.value)] })}
              >
                <option value="">+ Add condition…</option>
                {Object.entries(types).map(([k, l]) => (
                  <option key={k} value={k}>{l}</option>
                ))}
              </select>
              {empty ? (
                <div className="text-[11px] text-corp-accent2">
                  A rule with no conditions and no top/bottom limit is skipped, so it can&apos;t sweep every job.
                </div>
              ) : null}
            </div>
          </div>
        );
      })}
      <button
        type="button"
        className="jsp-btn-ghost text-xs"
        onClick={() =>
          onChange([
            ...rules,
            {
              id: `r${Date.now().toString(36)}`,
              name: "",
              enabled: true,
              action: "interested",
              conditions: [newCondition("score_min")],
              rank: { mode: null, n: 5 },
            },
          ])
        }
      >
        + Add rule
      </button>
    </div>
  );
}
