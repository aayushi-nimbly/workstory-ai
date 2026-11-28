import json

import pytest

from app.db import models as db
from app.llm import LLMUnavailableError
from app.services.embedding import embed_pending
from app.services.importer import import_experience
from app.services.prep import PrepInputs, create_session
from app.services.prep_questions import GenerationError, generate_questions
from tests.fakes import FakeLLM
from tests.test_importer import SAMPLE_PATH


@pytest.fixture
def indexed(db_session, fake_llm):
    import_experience(db_session, SAMPLE_PATH.read_bytes())
    embed_pending(db_session, fake_llm)
    return db_session


def questions_json(n=2, about=True, text="How did you design {}?"):
    return json.dumps(
        {
            "questions": [
                {
                    "question": text.format(i),
                    "follow_ups": ["What failed?", "What would you change?", "Extra?"],
                    "about_candidate_work": about and i == 0,
                }
                for i in range(n)
            ]
        }
    )


def scripted(topics_reply, questions_reply):
    """Fake model: first call returns topics, later calls return questions."""

    def reply(messages):
        if "senior technical interviewer. List" in messages[0].content:
            return topics_reply
        return questions_reply

    return FakeLLM(reply=reply)


TOPICS = json.dumps(
    {"topics": [{"name": n, "type": "technology", "why": "x"} for n in ("PostgreSQL", "GraphQL")]}
)


def test_generates_questions_per_topic(indexed):
    llm = scripted(TOPICS, questions_json())
    prep = create_session(indexed, PrepInputs(db.PrepKind.role, role="Backend Engineer"))

    count = generate_questions(indexed, llm, prep)

    assert count == 4
    assert prep.status == "ready"
    questions = prep.questions
    assert [q.topic for q in questions] == ["PostgreSQL", "PostgreSQL", "GraphQL", "GraphQL"]
    assert [q.position for q in questions] == [0, 1, 2, 3]
    assert questions[0].follow_ups == ["What failed?", "What would you change?"]  # capped at 2
    assert questions[0].coverage == "strong" and questions[2].coverage == "none"


def test_related_work_only_for_covered_topics(indexed):
    llm = scripted(TOPICS, questions_json())
    prep = create_session(indexed, PrepInputs(db.PrepKind.role, role="Backend Engineer"))
    generate_questions(indexed, llm, prep)

    question_prompts = [c["messages"][1].content for c in llm.chat_calls[1:]]
    assert "Candidate's related work" in question_prompts[0]  # PostgreSQL: strong
    assert "Candidate's related work" not in question_prompts[1]  # GraphQL: none

    pg_question, pg_conceptual = prep.questions[0], prep.questions[1]
    assert pg_question.related_project_ids  # about the candidate's work
    assert pg_conceptual.related_project_ids == []
    assert prep.questions[2].related_project_ids == []


def test_project_deep_dive_uses_project_details(indexed):
    llm = FakeLLM(reply=questions_json())
    prep = create_session(
        indexed, PrepInputs(db.PrepKind.project, project_id="proj-webhook-delivery")
    )
    count = generate_questions(indexed, llm, prep)

    assert count == 16  # 8 angles x 2 questions
    first_prompt = llm.chat_calls[0]["messages"][1].content
    assert first_prompt.startswith("Angle: Architecture")
    assert "Decision: Use a PostgreSQL table with SKIP LOCKED" in first_prompt
    assert all(q.related_project_ids in ([], ["proj-webhook-delivery"]) for q in prep.questions)


def test_regenerating_replaces_questions(indexed):
    llm = scripted(TOPICS, questions_json())
    prep = create_session(indexed, PrepInputs(db.PrepKind.role, role="Backend Engineer"))
    generate_questions(indexed, llm, prep)
    generate_questions(indexed, llm, prep)
    indexed.expire_all()
    assert len(prep.questions) == 4


def test_placeholder_text_is_retried_then_fails(indexed):
    llm = scripted(TOPICS, questions_json(text="<question about {}>"))
    prep = create_session(indexed, PrepInputs(db.PrepKind.role, role="Backend Engineer"))
    with pytest.raises(GenerationError):
        generate_questions(indexed, llm, prep)
    assert prep.status == "failed"
    assert "usable questions" in prep.error


def test_model_down_marks_session_failed(indexed):
    class Down(FakeLLM):
        def chat(self, *a, **k):
            raise LLMUnavailableError("connection refused")

    prep = create_session(indexed, PrepInputs(db.PrepKind.role, role="Backend Engineer"))
    with pytest.raises(LLMUnavailableError):
        generate_questions(indexed, Down(), prep)
    assert prep.status == "failed" and "connection refused" in prep.error


# ---------- API ----------


def test_generate_api_runs_in_background(make_api_client, indexed):
    client = make_api_client(scripted(TOPICS, questions_json()))
    created = client.post(
        "/prep/sessions", json={"kind": "role", "role": "Backend Engineer"}
    ).json()

    response = client.post(f"/prep/sessions/{created['id']}/generate")
    assert response.status_code == 202
    assert response.json()["status"] == "generating"

    # TestClient runs background tasks before returning; the session is now ready.
    body = client.get(f"/prep/sessions/{created['id']}").json()
    assert body["status"] == "ready"
    assert (body["topics_done"], body["topics_total"]) == (2, 2)
    assert len(body["questions"]) == 4
    assert all(not q["has_answer"] for q in body["questions"])


def test_generate_api_rejects_while_generating(make_api_client, indexed, db_session):
    client = make_api_client()
    created = client.post("/prep/sessions", json={"kind": "role", "role": "SDE"}).json()
    db_session.get(db.PrepSession, created["id"]).status = "generating"
    db_session.commit()
    assert client.post(f"/prep/sessions/{created['id']}/generate").status_code == 409


def test_failed_generation_can_be_retried(make_api_client, indexed):
    bad = make_api_client(scripted(TOPICS, "not json"))
    created = bad.post("/prep/sessions", json={"kind": "role", "role": "SDE"}).json()
    bad.post(f"/prep/sessions/{created['id']}/generate")
    assert bad.get(f"/prep/sessions/{created['id']}").json()["status"] == "failed"

    good = make_api_client(scripted(TOPICS, questions_json()))
    assert good.post(f"/prep/sessions/{created['id']}/generate").status_code == 202
    assert good.get(f"/prep/sessions/{created['id']}").json()["status"] == "ready"
