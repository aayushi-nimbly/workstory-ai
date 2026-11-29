import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { PrepForm } from "@/components/prep-form";
import { getPrepSessions, getProjects } from "@/lib/api";

export const metadata: Metadata = { title: "Interview Prep" };

const KIND: Record<string, string> = { role: "Role", jd: "JD", project: "Deep-dive" };

async function PrepContent() {
  const [projects, sessions] = await Promise.all([
    getProjects({ sort: "complexity" }),
    getPrepSessions(),
  ]);
  return (
    <>
      <PrepForm projects={projects.items.map((p) => ({ id: p.id, name: p.name }))} />
      {sessions.length ? (
        <div className="prep-history">
          <h2>History</h2>
          {sessions.map((s) => (
            <Link key={s.id} href={`/prep/${s.id}`} className="prep-row">
              <span className="chip">{KIND[s.kind]}</span>
              <span className="prep-row-title">{s.title}</span>
              <span className="prep-row-meta mono">
                {s.status === "ready"
                  ? `${s.answered_count}/${s.question_count} answered`
                  : s.status}
              </span>
            </Link>
          ))}
        </div>
      ) : null}
    </>
  );
}

export default function PrepPage() {
  return (
    <>
      <div className="page-header">
        <h1>Interview Prep</h1>
      </div>
      <Suspense fallback={<div className="loading">Loading…</div>}>
        <PrepContent />
      </Suspense>
    </>
  );
}
