"""Interview prep: role-, JD- and project-based preparation sessions."""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import models as db
from app.db.session import SessionFactory, get_db, get_session_factory
from app.llm import LLMProvider, LLMUnavailableError, get_llm
from app.services import prep as service
from app.services.prep_answers import AnswerGenerationError, answer_question
from app.services.prep_questions import run_generation, topic_progress
from app.services.prep_topics import analyse_session

router = APIRouter(prefix="/prep", tags=["interview prep"])

SessionDep = Annotated[Session, Depends(get_db)]


class CreatePrepRequest(BaseModel):
    kind: db.PrepKind
    role: str | None = Field(default=None, max_length=200)
    experience_level: str | None = Field(default=None, max_length=100)
    focus_areas: list[Annotated[str, Field(max_length=100)]] = Field(default=[], max_length=20)
    jd_text: str | None = Field(default=None, max_length=20_000)
    project_id: str | None = Field(default=None, max_length=100)


class PrepSessionSummaryOut(BaseModel):
    id: int
    kind: db.PrepKind
    title: str
    status: db.PrepStatus
    question_count: int
    answered_count: int
    created_at: datetime


class PrepQuestionOut(BaseModel):
    id: int
    position: int
    topic: str
    question: str
    follow_ups: list[str]
    related_project_ids: list[str]
    coverage: db.Coverage
    has_answer: bool


class PrepSessionOut(BaseModel):
    id: int
    kind: db.PrepKind
    title: str
    status: db.PrepStatus
    error: str | None
    inputs: dict[str, Any]
    requirements: list[dict[str, Any]]
    created_at: datetime
    topics_done: int
    topics_total: int
    questions: list[PrepQuestionOut]


def _session_out(prep: db.PrepSession) -> PrepSessionOut:
    done, total = topic_progress(prep)
    return PrepSessionOut(
        topics_done=done,
        topics_total=total,
        id=prep.id,
        kind=prep.kind,
        title=prep.title,
        status=prep.status,
        error=prep.error,
        inputs=prep.inputs,
        requirements=prep.requirements,
        created_at=prep.inserted_at,
        questions=[
            PrepQuestionOut(
                id=q.id,
                position=q.position,
                topic=q.topic,
                question=q.question,
                follow_ups=q.follow_ups,
                related_project_ids=q.related_project_ids,
                coverage=q.coverage,
                has_answer=q.answer is not None,
            )
            for q in prep.questions
        ],
    )


@router.post("/sessions", response_model=PrepSessionOut, status_code=status.HTTP_201_CREATED)
def create_prep_session(body: CreatePrepRequest, session: SessionDep) -> PrepSessionOut:
    inputs = service.PrepInputs(
        kind=body.kind,
        role=body.role,
        experience_level=body.experience_level,
        focus_areas=tuple(body.focus_areas),
        jd_text=body.jd_text,
        project_id=body.project_id,
    )
    try:
        prep = service.create_session(session, inputs)
    except service.PrepInputError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return _session_out(service.get_session(session, prep.id))


@router.get("/sessions", response_model=list[PrepSessionSummaryOut])
def list_prep_sessions(session: SessionDep) -> list[PrepSessionSummaryOut]:
    return [
        PrepSessionSummaryOut(
            id=s.session.id,
            kind=s.session.kind,
            title=s.session.title,
            status=s.session.status,
            question_count=s.question_count,
            answered_count=s.answered_count,
            created_at=s.session.inserted_at,
        )
        for s in service.list_sessions(session)
    ]


@router.get("/sessions/{session_id}", response_model=PrepSessionOut)
def get_prep_session(session_id: int, session: SessionDep) -> PrepSessionOut:
    prep = service.get_session(session, session_id)
    if prep is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Prep session not found")
    return _session_out(prep)


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_prep_session(session_id: int, session: SessionDep) -> Response:
    if not service.delete_session(session, session_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Prep session not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/sessions/{session_id}/analyse", response_model=PrepSessionOut)
def analyse_prep_session(
    session_id: int,
    session: SessionDep,
    llm: Annotated[LLMProvider, Depends(get_llm)],
) -> PrepSessionOut:
    """Work out the topics for the session and your coverage of each."""
    prep = service.get_session(session, session_id)
    if prep is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Prep session not found")
    try:
        analyse_session(session, llm, prep)
    except LLMUnavailableError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, f"The local model is unavailable ({exc})"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    return _session_out(service.get_session(session, session_id))


@router.post(
    "/sessions/{session_id}/generate",
    response_model=PrepSessionOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses={409: {"description": "Questions are already being generated"}},
)
def generate_prep_questions(
    session_id: int,
    background: BackgroundTasks,
    session: SessionDep,
    session_factory: Annotated[SessionFactory, Depends(get_session_factory)],
    llm: Annotated[LLMProvider, Depends(get_llm)],
) -> PrepSessionOut:
    """Generate (or regenerate) the session's questions in the background.

    Poll `GET /prep/sessions/{id}`: `status` moves to "ready" (or "failed"), and
    `topics_done` / `topics_total` show progress.
    """
    prep = service.get_session(session, session_id)
    if prep is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Prep session not found")
    if prep.status == db.PrepStatus.generating:
        raise HTTPException(status.HTTP_409_CONFLICT, "Questions are already being generated")

    prep.status = db.PrepStatus.generating.value
    prep.error = None
    session.commit()

    def task() -> None:
        with session_factory() as bg_session:
            run_generation(bg_session, llm, session_id)

    background.add_task(task)
    return _session_out(service.get_session(session, session_id))


# ---------- Answers ----------


class AnswerCitationOut(BaseModel):
    number: int
    chunk_id: str
    project_id: str | None
    project_name: str | None
    title: str


class PrepAnswerOut(BaseModel):
    question_id: int
    label: db.AnswerLabel
    answer: str
    explanation: str | None
    citations: list[AnswerCitationOut]
    concepts_to_study: list[str]
    model: str | None
    created_at: datetime


def _answer_out(answer: db.PrepAnswer) -> PrepAnswerOut:
    return PrepAnswerOut(
        question_id=answer.question_id,
        label=answer.label,
        answer=answer.answer,
        explanation=answer.explanation,
        citations=[AnswerCitationOut(**c) for c in answer.citations],
        concepts_to_study=answer.concepts_to_study,
        model=answer.model,
        created_at=answer.inserted_at,
    )


def _question_or_404(session: Session, question_id: int) -> db.PrepQuestion:
    question = session.get(db.PrepQuestion, question_id)
    if question is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Question not found")
    return question


@router.get("/questions/{question_id}/answer", response_model=PrepAnswerOut)
def get_prep_answer(question_id: int, session: SessionDep) -> PrepAnswerOut:
    """The saved answer, if "View Answer" was used before."""
    question = _question_or_404(session, question_id)
    if question.answer is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No answer generated yet")
    return _answer_out(question.answer)


@router.post("/questions/{question_id}/answer", response_model=PrepAnswerOut)
def view_prep_answer(
    question_id: int,
    session: SessionDep,
    llm: Annotated[LLMProvider, Depends(get_llm)],
    regenerate: bool = False,
) -> PrepAnswerOut:
    """Return the saved answer, or generate one from your evidence (first click)."""
    question = _question_or_404(session, question_id)
    try:
        answer = answer_question(session, llm, question, regenerate=regenerate)
    except LLMUnavailableError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, f"The local model is unavailable ({exc})"
        ) from exc
    except AnswerGenerationError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    return _answer_out(answer)
