"""Interview prep sessions: create, list and read.

Question generation and answers are added in later steps; this module owns the
session lifecycle and the inputs for each kind of preparation.
"""

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.db import models as db

MAX_TITLE = 80


class PrepInputError(ValueError):
    """The inputs don't make sense for the requested kind of preparation."""


@dataclass
class PrepInputs:
    kind: db.PrepKind
    role: str | None = None
    experience_level: str | None = None
    focus_areas: tuple[str, ...] = ()
    jd_text: str | None = None
    project_id: str | None = None


def _clip(text: str, limit: int = MAX_TITLE) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def _title(session: Session, inputs: PrepInputs) -> str:
    match inputs.kind:
        case db.PrepKind.role:
            assert inputs.role
            level = f" · {inputs.experience_level}" if inputs.experience_level else ""
            return _clip(f"{inputs.role}{level}")
        case db.PrepKind.jd:
            assert inputs.jd_text
            first_line = next(line for line in inputs.jd_text.splitlines() if line.strip())
            return _clip(f"JD: {first_line.strip()}")
        case db.PrepKind.project:
            project = session.get(db.Project, inputs.project_id)
            assert project is not None
            return _clip(f"Deep-dive: {project.name}")


def create_session(session: Session, inputs: PrepInputs) -> db.PrepSession:
    if inputs.kind == db.PrepKind.role and not (inputs.role or "").strip():
        raise PrepInputError("A role is required, e.g. 'Backend Python Developer'.")
    if inputs.kind == db.PrepKind.jd and len((inputs.jd_text or "").strip()) < 50:
        raise PrepInputError("Paste the job description (at least 50 characters).")
    if inputs.kind == db.PrepKind.project:
        if not inputs.project_id or session.get(db.Project, inputs.project_id) is None:
            raise PrepInputError(f"Unknown project '{inputs.project_id}'.")

    stored = {
        "role": (inputs.role or "").strip() or None,
        "experience_level": (inputs.experience_level or "").strip() or None,
        "focus_areas": [a.strip() for a in inputs.focus_areas if a.strip()],
        "jd_text": (inputs.jd_text or "").strip() or None,
        "project_id": inputs.project_id,
    }
    prep = db.PrepSession(
        kind=inputs.kind.value,
        title=_title(session, inputs),
        inputs={k: v for k, v in stored.items() if v},
        status=db.PrepStatus.draft.value,
    )
    session.add(prep)
    session.commit()
    return prep


@dataclass
class SessionSummary:
    session: db.PrepSession
    question_count: int
    answered_count: int


def list_sessions(session: Session, limit: int = 50) -> list[SessionSummary]:
    question_counts = (
        select(db.PrepQuestion.session_id, func.count().label("n"))
        .group_by(db.PrepQuestion.session_id)
        .subquery()
    )
    answered_counts = (
        select(db.PrepQuestion.session_id, func.count().label("n"))
        .join(db.PrepAnswer, db.PrepAnswer.question_id == db.PrepQuestion.id)
        .group_by(db.PrepQuestion.session_id)
        .subquery()
    )
    rows = session.execute(
        select(
            db.PrepSession,
            func.coalesce(question_counts.c.n, 0),
            func.coalesce(answered_counts.c.n, 0),
        )
        .outerjoin(question_counts, question_counts.c.session_id == db.PrepSession.id)
        .outerjoin(answered_counts, answered_counts.c.session_id == db.PrepSession.id)
        .order_by(db.PrepSession.id.desc())
        .limit(limit)
    ).all()
    return [SessionSummary(s, q, a) for s, q, a in rows]


def get_session(session: Session, session_id: int) -> db.PrepSession | None:
    return session.scalar(
        select(db.PrepSession)
        .where(db.PrepSession.id == session_id)
        .options(selectinload(db.PrepSession.questions).selectinload(db.PrepQuestion.answer))
    )


def delete_session(session: Session, session_id: int) -> bool:
    prep = session.get(db.PrepSession, session_id)
    if prep is None:
        return False
    session.delete(prep)
    session.commit()
    return True
