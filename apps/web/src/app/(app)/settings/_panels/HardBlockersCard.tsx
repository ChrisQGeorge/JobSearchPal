"use client";

// Settings → Jev scoring → Hard blockers. Every preference that feeds the
// score can be made a hard blocker: Jev is asked one yes/no question per
// blocker in the same scoring call, and a confident "yes" vetoes the job
// (always NO-GO, with the reason). Saved with the rest of the Jev panel.

export type BlockerDef = {
  key: string;
  label: string;
  source: string;
  default_hard: boolean;
  question: string;
};

export type BlockerSettings = {
  hard: Record<string, boolean>;
  questions: Record<string, string>;
  criteria_hard: Record<string, boolean>;
  answer_true: string;
  answer_false: string;
  veto_threshold: number;
  possible_threshold: number;
  auto_not_interested: "off" | "veto" | "nogo";
  definitions?: BlockerDef[];
  values?: Record<string, string | null>;
  dealbreaker_lines?: string[];
  criteria?: Array<{ id: number; category: string; value: string; notes: string | null; hard: boolean }>;
};

export function blockerPayload(b: BlockerSettings) {
  const crit: Record<string, boolean> = { ...b.criteria_hard };
  for (const c of b.criteria ?? []) crit[String(c.id)] = c.hard;
  return {
    hard: b.hard,
    questions: b.questions,
    criteria_hard: crit,
    answer_true: b.answer_true,
    answer_false: b.answer_false,
    veto_threshold: b.veto_threshold,
    possible_threshold: b.possible_threshold,
    auto_not_interested: b.auto_not_interested,
  };
}

const pctInput = "jsp-input text-xs py-1";

function QuestionBox({
  d,
  text,
  custom,
  onText,
  disabled,
}: {
  d: BlockerDef;
  text: string;
  custom: boolean;
  onText: (t: string) => void;
  disabled: boolean;
}) {
  return (
    <div className="mt-1">
      <div className="flex items-center gap-2">
        <span className="text-[10px] uppercase tracking-wider text-corp-muted">
          Question Jev is asked{d.key === "criterion" || d.key === "dealbreaker" ? " (for each one)" : ""}
        </span>
        {custom ? (
          <button
            type="button"
            className="text-[11px] text-corp-accent hover:underline ml-auto"
            onClick={() => onText(d.question)}
            disabled={disabled}
          >
            reset
          </button>
        ) : null}
      </div>
      <textarea
        className="jsp-input text-xs min-h-[44px]"
        value={text}
        onChange={(e) => onText(e.target.value)}
        disabled={disabled}
      />
    </div>
  );
}

export function HardBlockersCard({
  value: b,
  onChange,
  disabled,
}: {
  value: BlockerSettings;
  onChange: (b: BlockerSettings) => void;
  disabled: boolean;
}) {
  const defs = b.definitions ?? [];
  const set = (patch: Partial<BlockerSettings>) => onChange({ ...b, ...patch });
  const toggle = (key: string, on: boolean) => set({ hard: { ...b.hard, [key]: on } });
  const question = (d: BlockerDef) => b.questions[d.key] ?? d.question;
  const setQuestion = (d: BlockerDef, text: string) => {
    const questions = { ...b.questions };
    if (text.trim() === d.question || !text.trim()) delete questions[d.key];
    else questions[d.key] = text;
    set({ questions });
  };
  const bad = b.possible_threshold >= b.veto_threshold;
  const qbox = (d: BlockerDef) => (
    <QuestionBox
      d={d}
      text={question(d)}
      custom={b.questions[d.key] !== undefined}
      onText={(t) => setQuestion(d, t)}
      disabled={disabled}
    />
  );

  return (
    <div className="jsp-card p-4 space-y-3">
      <div>
        <h4 className="text-sm font-medium">Hard blockers (veto)</h4>
        <p className="text-[11px] text-corp-muted mt-1">
          Turn any of your preferences into a hard blocker. Jev is asked one yes/no question per
          blocker in the same scoring call (no extra API calls). When it&apos;s sure a blocker
          applies, the job is vetoed: always NO-GO, with the blocker named on the job. Postings
          whose own fields break a blocker (posted pay under your floor, an unacceptable remote
          policy, level or employment type) are vetoed without asking. Each question says to
          answer &ldquo;no&rdquo; when the posting doesn&apos;t say, so a veto means evidence,
          not a guess. Use <code>{"{value}"}</code> in a question for your preference value.
        </p>
      </div>

      <div className="flex flex-wrap items-center gap-3 text-xs">
        <label className="flex items-center gap-1.5">
          Veto when Jev is ≥
          <input
            type="number" min={1} max={100} className={pctInput} style={{ width: "4.5rem" }}
            value={Math.round(b.veto_threshold * 100)}
            onChange={(e) => set({ veto_threshold: Math.min(1, Math.max(0, Number(e.target.value) / 100)) })}
            disabled={disabled}
          />
          % sure
        </label>
        <label className="flex items-center gap-1.5">
          MAYBE (possible blocker) from
          <input
            type="number" min={0} max={99} className={pctInput} style={{ width: "4.5rem" }}
            value={Math.round(b.possible_threshold * 100)}
            onChange={(e) => set({ possible_threshold: Math.min(1, Math.max(0, Number(e.target.value) / 100)) })}
            disabled={disabled}
          />
          %
        </label>
        {bad ? <span className="text-corp-danger">The MAYBE level must be below the veto level.</span> : null}
      </div>

      <label className="flex flex-wrap items-center gap-2 text-xs">
        Automatically mark as not interested:
        <select
          className="jsp-input text-xs py-1 w-auto"
          value={b.auto_not_interested}
          onChange={(e) => set({ auto_not_interested: e.target.value as BlockerSettings["auto_not_interested"] })}
          disabled={disabled}
        >
          <option value="off">Never (I&apos;ll do it from the tracker)</option>
          <option value="veto">Jobs vetoed by a hard blocker</option>
          <option value="nogo">Every NO-GO job</option>
        </select>
        <span className="text-[11px] text-corp-muted">
          Only jobs still waiting for review (to review / reviewed / watching), after each score and
          when you save here. Logged on the job; bulk changes can be undone from the tracker.
        </span>
      </label>

      <div className="divide-y divide-corp-border/60 border-y border-corp-border/60">
        {defs
          .filter((d) => d.key !== "criterion" && d.key !== "dealbreaker")
          .map((d) => {
            const v = b.values?.[d.key];
            const unset = v === null || v === undefined;
            return (
              <div key={d.key} className="py-2">
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <label className="flex items-center gap-1.5 font-medium">
                    <input
                      type="checkbox"
                      checked={!!b.hard[d.key]}
                      onChange={(e) => toggle(d.key, e.target.checked)}
                      disabled={disabled}
                    />
                    {d.label}
                  </label>
                  <span className="text-corp-muted">
                    {unset ? (
                      <>Not set: {d.source}. It can&apos;t fire until you fill it in.</>
                    ) : v ? (
                      <>
                        Yours: <span className="text-corp-text">{v}</span> · {d.source}
                      </>
                    ) : (
                      <>{d.source}</>
                    )}
                  </span>
                </div>
                {b.hard[d.key] ? qbox(d) : null}
              </div>
            );
          })}

        {defs
          .filter((d) => d.key === "dealbreaker")
          .map((d) => (
            <div key={d.key} className="py-2">
              <label className="flex items-center gap-1.5 text-xs font-medium">
                <input
                  type="checkbox"
                  checked={!!b.hard.dealbreaker}
                  onChange={(e) => toggle("dealbreaker", e.target.checked)}
                  disabled={disabled}
                />
                Dealbreaker notes, one blocker per line
              </label>
              <p className="text-[11px] text-corp-muted mt-0.5">
                {b.dealbreaker_lines?.length ? (
                  <>Yours: <span className="text-corp-text">{b.dealbreaker_lines.join(" · ")}</span></>
                ) : (
                  <>None yet. Add them under {d.source}.</>
                )}
              </p>
              {b.hard.dealbreaker ? qbox(d) : null}
            </div>
          ))}

        {defs
          .filter((d) => d.key === "criterion")
          .map((d) => (
            <div key={d.key} className="py-2">
              <div className="text-xs font-medium">Unacceptable criteria</div>
              {b.criteria?.length ? (
                <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1">
                  {b.criteria.map((c) => (
                    <label key={c.id} className="flex items-center gap-1.5 text-xs" title={c.notes ?? undefined}>
                      <input
                        type="checkbox"
                        checked={c.hard}
                        onChange={(e) =>
                          set({
                            criteria: b.criteria!.map((x) => (x.id === c.id ? { ...x, hard: e.target.checked } : x)),
                          })
                        }
                        disabled={disabled}
                      />
                      <span className="text-corp-muted">{c.category}:</span> {c.value}
                    </label>
                  ))}
                </div>
              ) : (
                <p className="text-[11px] text-corp-muted mt-0.5">
                  None. Add them on Settings → Criteria List with tier &ldquo;unacceptable&rdquo;.
                </p>
              )}
              {b.criteria?.some((c) => c.hard) ? qbox(d) : null}
            </div>
          ))}
      </div>

      <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
        <div>
          <label className="jsp-label">What &ldquo;yes&rdquo; means (every blocker)</label>
          <textarea
            className="jsp-input text-xs min-h-[44px]"
            value={b.answer_true}
            onChange={(e) => set({ answer_true: e.target.value })}
            disabled={disabled}
          />
        </div>
        <div>
          <label className="jsp-label">What &ldquo;no&rdquo; means (every blocker)</label>
          <textarea
            className="jsp-input text-xs min-h-[44px]"
            value={b.answer_false}
            onChange={(e) => set({ answer_false: e.target.value })}
            disabled={disabled}
          />
        </div>
      </div>
    </div>
  );
}
