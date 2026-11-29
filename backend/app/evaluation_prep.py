"""Evaluate interview-prep answer labels against a labelled set of questions.

Question file format (JSON list):
    [{"id": "a1", "kind": "role", "topic": "Concurrency", "coverage": "strong",
      "question": "Why did you use Promise.allSettled ...?",
      "related_project_ids": ["proj-x"], "allowed_labels": ["experience_backed"]},
     {"id": "k1", "kind": "role", "topic": "Kafka", "coverage": "none",
      "question": "How do Kafka consumer groups rebalance?",
      "allowed_labels": ["knowledge_based"]},
     {"id": "d1", "kind": "project", "project_id": "proj-x", "topic": "Challenges and failures",
      "coverage": "strong", "question": "...", "allowed_labels": ["experience_backed"]}]

The most important number is false experience claims: questions whose only allowed
label is knowledge_based but that were answered as experience-backed or partially backed.

Each case runs in a throw-away prep session that is rolled back afterwards.

Usage:
    uv run workstory-eval-prep ../examples/eval-prep-questions.json --out ../eval/prep-results.md
"""

import argparse
import json
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.db import models as db
from app.llm import LLMProvider
from app.services.prep_answers import AnswerGenerationError, answer_question

LABELS = {label.value for label in db.AnswerLabel}


@dataclass
class PrepCase:
    id: str
    question: str
    topic: str
    allowed_labels: list[str]
    kind: str = "role"
    coverage: str = "none"
    related_project_ids: list[str] = field(default_factory=list)
    project_id: str | None = None
    notes: str = ""


@dataclass
class PrepResult:
    case: PrepCase
    label: str | None  # None when no answer could be generated
    seconds: float
    citations: int
    error: str | None = None

    @property
    def passed(self) -> bool:
        return self.label in self.case.allowed_labels

    @property
    def false_experience_claim(self) -> bool:
        return self.case.allowed_labels == ["knowledge_based"] and self.label in {
            "experience_backed",
            "partially_backed",
        }


def load_cases(path: Path) -> list[PrepCase]:
    cases = [PrepCase(**item) for item in json.loads(path.read_text(encoding="utf-8"))]
    ids = [c.id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("case ids must be unique")
    for c in cases:
        if not c.allowed_labels or set(c.allowed_labels) - LABELS:
            raise ValueError(f"{c.id}: allowed_labels must be from {sorted(LABELS)}")
        if c.kind == "project" and not c.project_id:
            raise ValueError(f"{c.id}: project cases need project_id")
    return cases


def run_case(session: Session, llm: LLMProvider, case: PrepCase) -> PrepResult:
    """Answer one case inside a savepoint that is always rolled back."""
    savepoint = session.begin_nested()
    started = time.perf_counter()
    try:
        inputs = {"project_id": case.project_id} if case.kind == "project" else {"role": "Eval"}
        prep = db.PrepSession(kind=case.kind, title="eval", inputs=inputs, status="ready")
        session.add(prep)
        session.flush()
        question = db.PrepQuestion(
            session_id=prep.id,
            position=0,
            topic=case.topic,
            question=case.question,
            coverage=case.coverage,
            related_project_ids=case.related_project_ids,
        )
        session.add(question)
        session.flush()
        session.refresh(question)
        try:
            answer = answer_question(session, llm, question, commit=False)
            label, citations, error = answer.label, len(answer.citations), None
        except AnswerGenerationError as exc:
            label, citations, error = None, 0, str(exc)
    finally:
        savepoint.rollback()
    return PrepResult(case, label, round(time.perf_counter() - started, 1), citations, error)


def render(results: list[PrepResult], source: str) -> str:
    passed = sum(r.passed for r in results)
    knowledge_only = [r for r in results if r.case.allowed_labels == ["knowledge_based"]]
    false_claims = [r for r in results if r.false_experience_claim]
    by_label = Counter(r.label or "no answer" for r in results)
    times = [r.seconds for r in results]
    lines = [
        "# Interview prep answer evaluation",
        "",
        f"- Cases: `{source}` ({len(results)})",
        f"- Run at: {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}",
        "",
        "| Metric | Result |",
        "|---|---|",
        f"| Correct label | {passed} / {len(results)} |",
        f"| False experience claims (no-experience questions answered as experience) | "
        f"{len(false_claims)} / {len(knowledge_only)} |",
        f"| Median time per answer | {statistics.median(times):.1f} s |" if times else "",
        "",
        "Labels given: " + ", ".join(f"{k} {v}" for k, v in sorted(by_label.items())),
        "",
        "## Mismatches",
        "",
    ]
    misses = [r for r in results if not r.passed]
    if not misses:
        lines.append("None.")
    for r in misses:
        lines.append(
            f"- **{r.case.id}** ({r.case.topic}) {r.case.question[:120]} — got "
            f"`{r.label or 'no answer'}`, allowed {', '.join(r.case.allowed_labels)}"
            + (f" ({r.error})" if r.error else "")
        )
    return "\n".join(line for line in lines if line is not None) + "\n"


def main(argv: list[str] | None = None) -> int:
    from app.db.session import get_engine
    from app.llm import get_llm

    parser = argparse.ArgumentParser(description="Evaluate interview-prep answer labels.")
    parser.add_argument("cases", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    llm = get_llm()
    results = []
    with Session(get_engine()) as session:
        for case in cases:
            result = run_case(session, llm, case)
            print(f"{case.id}: {result.label or 'no answer'} ({result.seconds}s)", flush=True)
            results.append(result)
        session.rollback()

    report = render(results, args.cases.name)
    print("\n" + report)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
