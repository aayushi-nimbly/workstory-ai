"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState, useTransition } from "react";

import { regenerateQuestions, viewAnswer } from "@/app/prep/actions";
import { AnswerText } from "@/components/assistant-chat";
import type { AnswerLabel, PrepAnswer, PrepQuestion } from "@/lib/api";

const LABEL: Record<AnswerLabel, string> = {
  experience_backed: "Experience-backed",
  partially_backed: "Partially backed",
  knowledge_based: "Knowledge-based",
};

function AnswerView({ answer, onRegenerate, busy }: { answer: PrepAnswer; onRegenerate: () => void; busy: boolean }) {
  const [highlight, setHighlight] = useState<number | null>(null);
  return (
    <div className="prep-answer">
      <div className="answer-head">
        <span className={`label label-${answer.label}`}>{LABEL[answer.label]}</span>
        <button className="link-button" onClick={onRegenerate} disabled={busy}>
          {busy ? "…" : "Regenerate"}
        </button>
      </div>
      <AnswerText text={answer.answer} onCite={(n) => setHighlight(n === highlight ? null : n)} />
      {answer.citations.length ? (
        <div className="chips prep-citations">
          {answer.citations.map((c) => (
            <Link
              key={c.number}
              href={c.project_id ? `/projects/${c.project_id}` : "#"}
              className={`chip proj-link${highlight === c.number ? " highlighted" : ""}`}
              title={c.title}
            >
              <span className="cite static">{c.number}</span>
              {c.project_name ?? "Pull request"}
            </Link>
          ))}
        </div>
      ) : null}
      {answer.explanation || answer.concepts_to_study.length ? (
        <details className="item">
          <summary>Explanation &amp; concepts to study</summary>
          <div className="item-body">
            {answer.explanation ? <p style={{ margin: "0 0 8px" }}>{answer.explanation}</p> : null}
            <div className="chips">
              {answer.concepts_to_study.map((c) => (
                <span key={c} className="chip">
                  {c}
                </span>
              ))}
            </div>
          </div>
        </details>
      ) : null}
    </div>
  );
}

export function QuestionCard({ question }: { question: PrepQuestion }) {
  const [answer, setAnswer] = useState<PrepAnswer | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pending, startTransition] = useTransition();

  function load(regenerate = false) {
    setError(null);
    startTransition(async () => {
      const result = await viewAnswer(question.id, regenerate);
      if (result.ok) setAnswer(result.data);
      else setError(result.error);
    });
  }

  return (
    <div className="prep-question">
      <p className="prep-q">{question.question}</p>
      {question.follow_ups.length ? (
        <details className="item">
          <summary>Follow-ups</summary>
          <ul className="item-body" style={{ margin: 0, paddingLeft: 18 }}>
            {question.follow_ups.map((f) => (
              <li key={f}>{f}</li>
            ))}
          </ul>
        </details>
      ) : null}
      {answer ? (
        <AnswerView answer={answer} onRegenerate={() => load(true)} busy={pending} />
      ) : (
        <div className="prep-actions">
          <button className="view-answer" onClick={() => load()} disabled={pending}>
            {pending ? "Writing answer…" : question.has_answer ? "Show answer" : "View answer"}
          </button>
          {error ? <span className="form-error">{error}</span> : null}
        </div>
      )}
    </div>
  );
}

export function RetryGeneration({ sessionId, label = "Try again" }: { sessionId: number; label?: string }) {
  const router = useRouter();
  const [pending, startTransition] = useTransition();
  return (
    <button
      className="link-button"
      disabled={pending}
      onClick={() =>
        startTransition(async () => {
          await regenerateQuestions(sessionId);
          router.refresh();
        })
      }
    >
      {pending ? "Starting…" : label}
    </button>
  );
}
