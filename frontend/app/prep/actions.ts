"use server";

import { redirect } from "next/navigation";

import { type PrepAnswer, type PrepSession, type Result, deleteRequest, postJson } from "@/lib/api";

export interface CreateState {
  error: string | null;
}

/** Create a prep session from the form, start generating questions, open it. */
export async function createPrepSession(_prev: CreateState, form: FormData): Promise<CreateState> {
  const kind = String(form.get("kind") ?? "role");
  const focus = String(form.get("focus_areas") ?? "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  const body = {
    kind,
    role: form.get("role") || null,
    experience_level: form.get("experience_level") || null,
    focus_areas: focus,
    jd_text: form.get("jd_text") || null,
    project_id: form.get("project_id") || null,
  };
  const created = await postJson<PrepSession>("/prep/sessions", body);
  if (!created.ok) return { error: created.error };

  const started = await postJson<PrepSession>(`/prep/sessions/${created.data.id}/generate`);
  if (!started.ok) return { error: started.error };
  redirect(`/prep/${created.data.id}`);
}

export async function regenerateQuestions(sessionId: number): Promise<Result<PrepSession>> {
  return postJson<PrepSession>(`/prep/sessions/${sessionId}/generate`);
}

export async function viewAnswer(questionId: number, regenerate = false): Promise<Result<PrepAnswer>> {
  return postJson<PrepAnswer>(`/prep/questions/${questionId}/answer${regenerate ? "?regenerate=true" : ""}`);
}

export async function deletePrepSession(sessionId: number): Promise<void> {
  await deleteRequest(`/prep/sessions/${sessionId}`);
  redirect("/prep");
}
