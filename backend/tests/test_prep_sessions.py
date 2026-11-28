import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.db import models as db
from app.services.importer import import_experience
from tests.test_importer import SAMPLE_PATH

JD = """Senior Backend Engineer (Python)
We are looking for an engineer with strong Python, FastAPI and PostgreSQL experience,
who has designed reliable distributed systems and worked with message queues."""


@pytest.fixture
def client(make_api_client):
    return make_api_client()


@pytest.fixture
def imported(db_session):
    import_experience(db_session, SAMPLE_PATH.read_bytes())


# ---------- Creating sessions ----------


def test_create_role_session(client):
    response = client.post(
        "/prep/sessions",
        json={
            "kind": "role",
            "role": "Backend Python Developer",
            "experience_level": "3-4 years",
            "focus_areas": ["Python", " Databases ", ""],
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["title"] == "Backend Python Developer · 3-4 years"
    assert body["status"] == "draft"
    assert body["inputs"]["focus_areas"] == ["Python", "Databases"]
    assert body["questions"] == []


def test_create_jd_session_uses_first_line_as_title(client):
    body = client.post("/prep/sessions", json={"kind": "jd", "jd_text": JD}).json()
    assert body["title"] == "JD: Senior Backend Engineer (Python)"
    assert body["inputs"]["jd_text"].startswith("Senior Backend Engineer")


def test_create_project_session(client, imported):
    body = client.post(
        "/prep/sessions", json={"kind": "project", "project_id": "proj-webhook-delivery"}
    ).json()
    assert body["title"] == "Deep-dive: Reliable webhook delivery with retries"


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"kind": "role"}, "A role is required"),
        ({"kind": "role", "role": "   "}, "A role is required"),
        ({"kind": "jd", "jd_text": "Python dev"}, "at least 50 characters"),
        ({"kind": "project", "project_id": "proj-nope"}, "Unknown project"),
    ],
)
def test_invalid_inputs_rejected(client, payload, message):
    response = client.post("/prep/sessions", json=payload)
    assert response.status_code == 422
    assert message in response.json()["detail"]


def test_unknown_kind_rejected(client):
    assert client.post("/prep/sessions", json={"kind": "quiz"}).status_code == 422


# ---------- Reading, listing, deleting ----------


def _add_questions(db_session, session_id: int, answered: int = 1) -> None:
    for i in range(3):
        q = db.PrepQuestion(
            session_id=session_id,
            position=i,
            topic="Databases",
            question=f"Question {i}?",
            follow_ups=["Why?"],
            coverage="partial",
        )
        db_session.add(q)
        db_session.flush()
        if i < answered:
            db_session.add(
                db.PrepAnswer(question_id=q.id, label="knowledge_based", answer="Because.")
            )
    db_session.commit()


def test_get_session_with_questions(client, db_session):
    created = client.post("/prep/sessions", json={"kind": "role", "role": "SDE-2"}).json()
    _add_questions(db_session, created["id"])

    body = client.get(f"/prep/sessions/{created['id']}").json()
    assert [q["question"] for q in body["questions"]] == [
        "Question 0?",
        "Question 1?",
        "Question 2?",
    ]
    assert [q["has_answer"] for q in body["questions"]] == [True, False, False]
    assert body["questions"][0]["coverage"] == "partial"


def test_list_sessions_with_counts(client, db_session):
    first = client.post("/prep/sessions", json={"kind": "role", "role": "SDE-2"}).json()
    client.post("/prep/sessions", json={"kind": "jd", "jd_text": JD})
    _add_questions(db_session, first["id"], answered=2)

    listed = client.get("/prep/sessions").json()
    assert [s["kind"] for s in listed] == ["jd", "role"]  # newest first
    role = listed[1]
    assert (role["question_count"], role["answered_count"]) == (3, 2)
    assert (listed[0]["question_count"], listed[0]["answered_count"]) == (0, 0)


def test_delete_session_removes_questions_and_answers(client, db_session):
    created = client.post("/prep/sessions", json={"kind": "role", "role": "SDE-2"}).json()
    _add_questions(db_session, created["id"])

    assert client.delete(f"/prep/sessions/{created['id']}").status_code == 204
    assert client.get(f"/prep/sessions/{created['id']}").status_code == 404
    assert db_session.scalar(select(func.count()).select_from(db.PrepQuestion)) == 0
    assert db_session.scalar(select(func.count()).select_from(db.PrepAnswer)) == 0


def test_missing_session_404(client):
    assert client.get("/prep/sessions/999").status_code == 404
    assert client.delete("/prep/sessions/999").status_code == 404


# ---------- Constraints ----------


def test_invalid_answer_label_rejected(client, db_session):
    created = client.post("/prep/sessions", json={"kind": "role", "role": "SDE-2"}).json()
    q = db.PrepQuestion(session_id=created["id"], position=0, topic="t", question="q?")
    db_session.add(q)
    db_session.flush()
    db_session.add(db.PrepAnswer(question_id=q.id, label="guess", answer="x"))
    with pytest.raises(IntegrityError):
        db_session.flush()
