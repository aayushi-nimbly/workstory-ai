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
- Both questions must test the topic itself. A question about a project must be about how the \
topic shows up in that project, not about some other part of it.
- When "Candidate's related work" is given and it genuinely involves the topic, make the FIRST \
question about that work by name, and the second one conceptual. If the work does not really \
involve the topic, make both questions conceptual.
- Only refer to details that are written in the related work. Never assume features, failures \
or scenarios that are not described there.
- Never repeat or rephrase a question from "Already asked".
- Match the difficulty to the role and experience level.
- Follow-ups go deeper: trade-offs, failure cases, scale, alternatives."""

PROJECT_PROMPT = """\
You are a senior technical interviewer doing a deep-dive on one project the candidate built. \
Write exactly two questions about this project from the angle given, each with two short \
follow-up questions.

Rules:
- Ask about THIS project from the given angle, using the details listed for that angle. \
Never invent details that are not in the project description.
- Never repeat or rephrase a question from "Already asked"; pick different details instead.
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

# "you used a StatefulSet ..." — framing that assumes the candidate did something.
ASSUMED_EXPERIENCE = re.compile(
    r"\byou\s+(used|implemented|built|designed|added|chose|wrote|migrated|deployed|set up|"
    r"configured|introduced|created|developed)\b|\byour\s+(project|work|implementation)\b",
    re.IGNORECASE,
)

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


def _related_brief(project: db.Project) -> str:
    """Short brief for role/JD questions: summary and a few concrete contributions."""
    lines = [f"- {project.name}: {project.summary}"]
    lines += [f"  Did: {c}" for c in project.my_contributions[:3]]
    return "\n".join(lines)


def _num(value: object) -> str:
    """1230.0 -> "1230", 0.3 -> "0.3", None -> "n/a"."""
    if value is None:
        return "n/a"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _angle_details(project: db.Project, angle: str) -> list[str]:
    decisions = [
        f"Decision: {d.get('decision')} (why: {d.get('reasoning')}; "
        f"trade-off: {d.get('tradeoffs') or 'not recorded'})"
        for d in project.decisions[:5]
    ]
    challenges = [
        f"Challenge: {c.get('challenge')} -> {c.get('solution')}" for c in project.challenges[:5]
    ]
    contributions = [f"Did: {c}" for c in project.my_contributions[:6]]
    metrics = [
        f"Outcome: {m.get('name')}: {_num(m.get('before'))} -> {_num(m.get('after'))} "
        f"{m.get('unit') or ''}".rstrip()
        for m in project.metrics
    ]
    implementation = [f"Implementation: {project.implementation}"]
    if project.architecture:
        implementation.append(f"Architecture: {project.architecture}")
    hard = [f"What made it hard: {project.complexity_reason}"] if project.complexity_reason else []
    by_angle = {
        "Architecture": implementation,
        "Key decisions and trade-offs": decisions or implementation,
        "Challenges and failures": challenges or contributions,
        "Data and database design": implementation + decisions,
        "Scaling and performance": hard + metrics + implementation,
        "Reliability and error handling": challenges + hard,
        "Testing and rollout": contributions,
        "Outcomes and lessons learned": metrics
        + contributions
        + [f"Unverified: {u}" for u in project.uncertainties],
    }
    return by_angle.get(angle, implementation + contributions)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower())) - {
        "the",
        "a",
        "you",
        "your",
        "how",
        "did",
        "what",
        "and",
        "to",
        "of",
        "in",
        "for",
        "was",
        "were",
        "this",
        "that",
        "with",
        "can",
        "walk",
        "me",
        "through",
    }


def too_similar(question: str, asked: list[str], threshold: float = 0.5) -> bool:
    """Word-overlap check so a rephrased duplicate is not saved twice."""
    words = _words(question)
    for other in asked:
        other_words = _words(other)
        union = words | other_words
        if union and len(words & other_words) / len(union) >= threshold:
            return True
    return False


def _asked_block(asked: list[str]) -> str:
    if not asked:
        return ""
    return "\n\nAlready asked (do not repeat or rephrase):\n" + "\n".join(
        f"- {q}" for q in asked[-20:]
    )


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
    session: Session,
    llm: LLMProvider,
    prep: db.PrepSession,
    topic: dict,
    asked: list[str] | None = None,
) -> tuple[list[GeneratedQuestion], list[str]]:
    """New (non-duplicate) questions for one topic and the project ids they may refer to."""
    asked = asked or []
    if prep.kind == db.PrepKind.project:
        project = session.get(db.Project, prep.inputs["project_id"])
        details = "\n".join(f"  {line}" for line in _angle_details(project, topic["name"]))
        user = (
            f"Angle: {topic['name']}\n\nProject: {project.name}\n  {project.summary}\n"
            f"Details for this angle:\n{details}{_asked_block(asked)}"
        )
        system, project_ids = PROJECT_PROMPT, [project.id]
    else:
        related = [
            p
            for p in (session.get(db.Project, pid) for pid in topic.get("evidence_projects", []))
            if p is not None
        ][:2]
        user = f"{_context_line(prep)}\nTopic: {topic['name']}"
        if related and topic.get("coverage") != db.Coverage.none.value:
            user += "\n\nCandidate's related work:\n" + "\n".join(
                _related_brief(p) for p in related
            )
        else:
            related = []
        user += _asked_block(asked)
        system, project_ids = SYSTEM_PROMPT, [p.id for p in related]

    gap = prep.kind != db.PrepKind.project and not project_ids
    for _ in range(2):
        fresh = []
        for q in _ask(llm, system, user):
            if gap and ASSUMED_EXPERIENCE.search(q.question):
                # A gap topic must not be framed as something the candidate already did.
                logger.info("Dropped question assuming experience: %.100s", q.question)
                continue
            if not too_similar(q.question, asked + [f.question for f in fresh]):
                fresh.append(q)
        if fresh:
            return fresh, project_ids
        logger.info("All questions for topic %r duplicated earlier ones; retrying", topic["name"])
    return [], project_ids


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
        asked: list[str] = []
        for index, topic in enumerate(topics):
            questions, project_ids = questions_for_topic(session, llm, prep, topic, asked)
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
                asked.append(q.question)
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
