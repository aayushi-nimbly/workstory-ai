"use client";

import { useActionState, useState } from "react";

import { type CreateState, createPrepSession } from "@/app/prep/actions";

const TABS = [
  ["role", "Role"],
  ["jd", "Job description"],
  ["project", "Project deep-dive"],
] as const;

export function PrepForm({ projects }: { projects: { id: string; name: string }[] }) {
  const [kind, setKind] = useState<(typeof TABS)[number][0]>("role");
  const [state, action, pending] = useActionState<CreateState, FormData>(createPrepSession, {
    error: null,
  });

  return (
    <form action={action} className="prep-form">
      <div className="seg prep-tabs">
        {TABS.map(([value, label]) => (
          <button
            key={value}
            type="button"
            className={kind === value ? "on" : ""}
            onClick={() => setKind(value)}
          >
            {label}
          </button>
        ))}
      </div>
      <input type="hidden" name="kind" value={kind} />

      {kind === "role" ? (
        <div className="prep-fields">
          <input name="role" placeholder="Role, e.g. Backend Python Developer" required />
          <input name="experience_level" placeholder="Experience, e.g. 3-4 years" />
          <input name="focus_areas" placeholder="Focus areas (comma separated, optional)" />
        </div>
      ) : kind === "jd" ? (
        <textarea name="jd_text" placeholder="Paste the job description…" rows={7} required minLength={50} />
      ) : (
        <select name="project_id" required defaultValue="">
          <option value="" disabled>
            Choose a project
          </option>
          {projects.map((p) => (
            <option key={p.id} value={p.id}>
              {p.name}
            </option>
          ))}
        </select>
      )}

      <div className="prep-submit">
        <button type="submit" disabled={pending}>
          {pending ? "Starting…" : "Generate questions"}
        </button>
        {state.error ? <span className="form-error">{state.error}</span> : null}
      </div>
    </form>
  );
}
