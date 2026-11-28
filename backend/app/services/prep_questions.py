"""Generate interview questions for a prep session, topic by topic.

For each topic the model writes two questions with follow-ups:
- strong/partial coverage: one about the engineer's own project, one conceptual;
- no coverage: two conceptual questions (so gaps can still be prepared);
- project deep-dive: both about the chosen project, from the angle of the topic.

Questions are saved after every topic, so progress is visible and a failure keeps
what was already generated. Runs as a background task for API requests.
"""

import json
import logging
import re
from dataclasses import dataclass

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.db import models as db
from app.llm import ChatMessage, LLMProvider
from app.services.prep_topics import analyse_session

logger = logging.getLogger(__name__)

QUESTIONS_PER_TOPIC = 2
FOLLOW_UPS = 2
MAX_TOPICS_FOR_QUESTIONS = 12

SYSTEM_PROMPT = """\
You are a senior technical interviewer preparing questions for one candidate. Write exactly \
two interview questions for the topic given, each with two short follow-up questions an \
interviewer would ask next.

Rules:
- Questions must be specific and technical, the way a real interviewer asks them. No yes/no \
questions, no "tell me about yourself".
- When "Candidate's related work" is given, make the FIRST question about that work by name \
(e.g. how they designed it, a decision they made, what could fail), and the second one \
conceptual. Only mention projects listed there; never invent the candidate's work.
- When no related work is given, both questions are conceptual for the topic.
- Match the difficulty to the role and experience level.
- Follow-ups go deeper: trade-offs, failure cases, scale, alternatives."""

PROJECT_PROMPT = """\
You are a senior technical interviewer doing a deep-dive on one project the candidate built. \
Write exactly two questions about this project from the angle given, each with two short \
follow-up questions.

Rules:
- Ask about THIS project, using its real details (decisions, challenges, implementation). \
Never invent details that are not in the project description.
- Questions should make the candidate explain reasoning, trade-offs and failure handling, \
not just describe features.
- Follow-ups go deeper: what would break, what you would change, alternatives considered."""

SCHEMA = {
    "type": "object",
    "properties": {
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "follow_ups": {"type": "array", "items": {"type": "string"}},
                    "about_candidate_work": {"type": "boolean"},
                },
                "required": ["question", "follow_ups", "about_candidate_work"],
            },
        }
    },
    "required": ["questions"],
}

_LEAK = re.compile(r"<[^>]*>|\bProject (Alpha|Beta|Gamma)\b", re.IGNORECASE)


class GenerationError(RuntimeError):
    pass


@dataclass
class GeneratedQuestion:
    question: str
    follow_ups: list[str]
    about_candidate_work: bool


def _context_line(prep: db.PrepSession) -> str:
    inputs = prep.inputs
    if prep.kind == db.PrepKind.jd:
        extracted = inputs.get("extracted") or {}
        role = extracted.get("role") or "the role in the job description"
        level = extracted.get("experience_level")
        return f"Role: {role}" + (f" ({level})" if level else "")
    if prep.kind == db.PrepKind.role:
        level = inputs.get("experience_level")
        return f"Role: {inputs['role']}" + (f" ({level})" if level else "")
    return ""


def _project_brief(project: db.Project, detailed: bool = False) -> str:
    lines = [f"- {project.name}: {project.summary}"]
    if detailed:
        lines += [f"  Problem: {project.problem}", f"  Implementation: {project.implementation}"]
        lines += [f"  Contribution: {c}" for c in project.my_contributions[:5]]
        lines += [
            f"  Decision: {d.get('decision')} (why: {d.get('reasoning')})"
            for d in project.decisions[:4]
        ]
        lines += [
            f"  Challenge: {c.get('challenge')} -> {c.get('solution')}"
            for c in project.challenges[:4]
        ]
        if project.complexity_reason:
            lines.append(f"  What made it hard: {project.complexity_reason}")
    return "\n".join(lines)


def _parse(reply: str) -> list[GeneratedQuestion]:
    match = re.search(r"\{.*\}", reply, re.DOTALL)
    data = json.loads(match.group(0) if match else reply)
    questions = []
    for item in data.get("questions", [])[:QUESTIONS_PER_TOPIC]:
        text = str(item.get("question", "")).strip()
        if not text:
            continue
        if _LEAK.search(text):
            raise ValueError("placeholder text in question")
        follow_ups = [str(f).strip() for f in item.get("follow_ups", []) if str(f).strip()]
        questions.append(
            GeneratedQuestion(text, follow_ups[:FOLLOW_UPS], bool(item.get("about_candidate_work")))
        )
    if not questions:
        raise ValueError("no questions in reply")
    return questions


def _ask(llm: LLMProvider, system: str, user: str) -> list[GeneratedQuestion]:
    messages = [ChatMessage("system", system), ChatMessage("user", user)]
    for attempt in (1, 2):
        reply = llm.chat(messages, json_schema=SCHEMA, temperature=0.3)
        try:
            return _parse(reply)
        except (ValueError, json.JSONDecodeError, AttributeError) as exc:
            logger.warning("Unusable question reply (attempt %s): %s", attempt, exc)
    raise GenerationError("the model did not return usable questions")


def questions_for_topic(
    session: Session, llm: LLMProvider, prep: db.PrepSession, topic: dict
) -> tuple[list[GeneratedQuestion], list[str]]:
    """Questions for one topic and the project ids they may refer to."""
    if prep.kind == db.PrepKind.project:
        project = session.get(db.Project, prep.inputs["project_id"])
        user = f"Angle: {topic['name']}\n\nProject:\n{_project_brief(project, detailed=True)}"
        return _ask(llm, PROJECT_PROMPT, user), [project.id]

    related = [
        p
        for p in (session.get(db.Project, pid) for pid in topic.get("evidence_projects", []))
        if p is not None
    ][:2]
    user = f"{_context_line(prep)}\nTopic: {topic['name']}"
    if related and topic.get("coverage") != db.Coverage.none.value:
        user += "\n\nCandidate's related work:\n" + "\n".join(_project_brief(p) for p in related)
    else:
        related = []
    return _ask(llm, SYSTEM_PROMPT, user), [p.id for p in related]


def generate_questions(session: Session, llm: LLMProvider, prep: db.PrepSession) -> int:
    """Generate (or regenerate) all questions for a session. Returns how many were saved."""
    prep.status = db.PrepStatus.generating.value
    prep.error = None
    session.execute(delete(db.PrepQuestion).where(db.PrepQuestion.session_id == prep.id))
    session.commit()

    try:
        if not prep.requirements:
            analyse_session(session, llm, prep)

        topics = prep.requirements[:MAX_TOPICS_FOR_QUESTIONS]
        position = 0
        for index, topic in enumerate(topics):
            questions, project_ids = questions_for_topic(session, llm, prep, topic)
            for q in questions:
                session.add(
                    db.PrepQuestion(
                        session_id=prep.id,
                        position=position,
                        topic=topic["name"],
                        question=q.question,
                        follow_ups=q.follow_ups,
                        related_project_ids=project_ids if q.about_candidate_work else [],
                        coverage=topic.get("coverage", db.Coverage.none.value),
                    )
                )
                position += 1
            # Mark progress on the topic itself so the UI can show it.
            prep.requirements = [
                {**t, "questions_generated": True} if i == index else t
                for i, t in enumerate(prep.requirements)
            ]
            session.commit()
    except Exception as exc:  # any failure must leave the session retryable
        session.rollback()
        prep.status = db.PrepStatus.failed.value
        prep.error = str(exc)
        session.commit()
        logger.warning("Question generation failed for prep session %s: %s", prep.id, exc)
        raise

    prep.status = db.PrepStatus.ready.value
    session.commit()
    return position


def run_generation(session: Session, llm: LLMProvider, session_id: int) -> None:
    """Background-task entry point: never raises."""
    prep = session.get(db.PrepSession, session_id)
    if prep is None:
        return
    try:
        count = generate_questions(session, llm, prep)
        logger.info("Prep session %s: %s questions generated", session_id, count)
    except Exception:
        logger.exception("Prep session %s: generation failed", session_id)


def topic_progress(prep: db.PrepSession) -> tuple[int, int]:
    """(topics done, topics planned) for the progress indicator."""
    planned = prep.requirements[:MAX_TOPICS_FOR_QUESTIONS]
    return sum(1 for t in planned if t.get("questions_generated")), len(planned)
