"use client";

// Header button on the job page: start an auto-apply run (an LLM agent
// applying in the live browser on the Auto Apply page). Optional per-run
// instructions; auto-submit is off unless ticked — by default the agent
// asks before the final submit.

import { useRouter } from "next/navigation";
import { useState } from "react";
import { api, ApiError } from "@/lib/api";

export function AutoApplyButton({ jobId }: { jobId: number }) {
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const [instructions, setInstructions] = useState("");
  const [autoSubmit, setAutoSubmit] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  async function start() {
    setBusy(true);
    setErr(null);
    try {
      const run = await api.post<{ id: number }>(`/api/v1/autoapply/jobs/${jobId}/runs`, {
        instructions: instructions.trim() || null,
        auto_submit: autoSubmit,
      });
      router.push(`/apply?run=${run.id}`);
    } catch (e) {
      setErr(e instanceof ApiError ? e.info.message : "Couldn't start the run.");
      setBusy(false);
    }
  }

  return (
    <div className="relative">
      <button className="jsp-btn-ghost" onClick={() => setOpen((v) => !v)} title="Let the agent apply in the live browser">
        Auto-apply
      </button>
      {open ? (
        <div className="absolute right-0 z-30 mt-2 w-80 jsp-card p-3 space-y-2 shadow-lg">
          <div className="text-sm font-medium">Auto-apply to this job</div>
          <textarea
            className="jsp-input text-sm min-h-[70px]"
            placeholder="Instructions for this run (optional) — e.g. “use my personal email”, “salary: 140k”"
            value={instructions}
            onChange={(e) => setInstructions(e.target.value)}
          />
          <label className="flex items-start gap-2 text-xs">
            <input type="checkbox" className="mt-0.5" checked={autoSubmit} onChange={(e) => setAutoSubmit(e.target.checked)} />
            <span>
              Submit without asking me
              <span className="block text-corp-muted">Off: the agent stops and asks you to approve the final submit.</span>
            </span>
          </label>
          {err ? <div className="text-xs text-corp-danger">{err}</div> : null}
          <div className="flex gap-2">
            <button className="jsp-btn-primary text-sm" disabled={busy} onClick={start}>
              {busy ? "Starting…" : "Start"}
            </button>
            <button className="jsp-btn-ghost text-sm" onClick={() => setOpen(false)}>
              Cancel
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}
