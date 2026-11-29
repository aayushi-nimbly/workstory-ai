import Link from "next/link";
import { notFound } from "next/navigation";
import { Suspense } from "react";

import { deletePrepSession } from "@/app/prep/actions";
import { AutoRefresh } from "@/components/auto-refresh";
import { QuestionCard, RetryGeneration } from "@/components/prep-question";
import { type PrepQuestion, getPrepSession } from "@/lib/api";

const COVERAGE_LABEL = { strong: "Strong", partial: "Partial", none: "Gap" } as const;

async function SessionContent({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const prep = await getPrepSession(id);
  if (!prep) notFound();

  const byTopic = new Map<string, PrepQuestion[]>();
  for (const q of prep.questions) byTopic.set(q.topic, [...(byTopic.get(q.topic) ?? []), q]);
  const generating = prep.status === "generating";
  const progress = prep.topics_total ? Math.round((prep.topics_done / prep.topics_total) * 100) : 0;

  return (
    <>
      <Link href="/prep" className="back">
        ← Interview Prep
      </Link>
      <div className="page-header">
        <h1>{prep.title}</h1>
        <form action={deletePrepSession.bind(null, prep.id)}>
          <button className="link-button danger">Delete</button>
        </form>
      </div>

      {generating ? (
        <div className="prep-progress">
          <AutoRefresh />
          <div className="bar">
            <i style={{ width: `${Math.max(progress, 4)}%` }} />
          </div>
          <span className="mono">
            {prep.topics_total
              ? `Writing questions… ${prep.topics_done}/${prep.topics_total} topics`
              : "Working out the topics…"}
          </span>
        </div>
      ) : null}

      {prep.status === "failed" ? (
        <div className="error-box" style={{ marginBottom: 16 }}>
          <h2>Generation stopped</h2>
          <p style={{ margin: 0, color: "var(--text-muted)" }}>{prep.error}</p>
          <RetryGeneration sessionId={prep.id} />
        </div>
      ) : null}

      {prep.requirements.length ? (
        <div className="coverage">
          {prep.requirements.map((r) => (
            <span key={r.name} className={`cov cov-${r.coverage}`} title={r.reason}>
              {r.name}
              {r.importance === "nice_to_have" ? <em> · nice to have</em> : null}
              <b>{COVERAGE_LABEL[r.coverage]}</b>
            </span>
          ))}
        </div>
      ) : null}

      {[...byTopic].map(([topic, questions]) => (
        <section key={topic} className="prep-topic">
          <h2>
            {topic}
            <span className={`cov-dot cov-${questions[0].coverage}`} />
          </h2>
          {questions.map((q) => (
            <QuestionCard key={q.id} question={q} />
          ))}
        </section>
      ))}

      {prep.status === "ready" ? (
        <div className="prep-footer">
          <RetryGeneration sessionId={prep.id} label="Regenerate all questions" />
        </div>
      ) : null}
    </>
  );
}

export default function PrepSessionPage({ params }: { params: Promise<{ id: string }> }) {
  return (
    <Suspense fallback={<div className="loading">Loading…</div>}>
      <SessionContent params={params} />
    </Suspense>
  );
}
