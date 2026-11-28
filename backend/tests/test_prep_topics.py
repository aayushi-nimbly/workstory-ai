import json

import pytest

from app.db import models as db
from app.services.embedding import embed_pending
from app.services.importer import import_experience
from app.services.prep_topics import (
    Topic,
    _skill_index,
    assess_coverage,
    jd_requirements,
    role_topics,
)
from tests.fakes import FakeLLM
from tests.test_importer import SAMPLE_PATH


@pytest.fixture
def indexed(db_session, fake_llm):
    import_experience(db_session, SAMPLE_PATH.read_bytes())
    embed_pending(db_session, fake_llm)
    return db_session


def topics_reply(*names):
    return json.dumps({"topics": [{"name": n, "type": "technology", "why": "core"} for n in names]})


# ---------- Topics from the model ----------


def test_role_topics_include_focus_areas_and_dedupe():
    llm = FakeLLM(reply=topics_reply("PostgreSQL", "postgresql", "REST API design", ""))
    topics = role_topics(llm, "Backend Python Developer", "3-4 years", ["Python", "PostgreSQL"])
    assert [t.name for t in topics] == ["Python", "PostgreSQL", "REST API design"]
    request = llm.chat_calls[0]["messages"][1].content
    assert "Experience: 3-4 years" in request and "Focus areas: Python, PostgreSQL" in request


def test_jd_requirements_with_importance():
    llm = FakeLLM(
        reply=json.dumps(
            {
                "role": "Senior Backend Engineer",
                "experience_level": "5+ years",
                "required": [{"name": "Python", "type": "technology"}],
                "nice_to_have": [{"name": "Kafka", "type": "technology"}],
            }
        )
    )
    topics, extracted = jd_requirements(llm, "We need Python. Kafka is a plus.")
    assert [(t.name, t.importance) for t in topics] == [
        ("Python", "required"),
        ("Kafka", "nice_to_have"),
    ]
    assert extracted == {"role": "Senior Backend Engineer", "experience_level": "5+ years"}


def test_invalid_model_json_raises_after_retry():
    llm = FakeLLM(reply="not json")
    with pytest.raises(ValueError):
        role_topics(llm, "SDE-2", None, [])
    assert len(llm.chat_calls) == 2


# ---------- Coverage rules ----------


@pytest.mark.parametrize(
    "name, type_, coverage, reason",
    [
        ("PostgreSQL", "technology", "strong", "Hands-on"),  # skill, implemented
        ("postgres", "technology", "strong", "Hands-on"),  # alias
        ("Redis", "technology", "partial", "existing Redis setup"),  # skill, only used
        ("Kafka", "technology", "none", "Only discussed"),  # skill, only discussed
        ("System Design", "concept", "strong", "projects in System Design"),  # category
        ("GraphQL", "technology", "none", "No evidence"),  # unknown, never mentioned
        ("SKIP LOCKED", "technology", "partial", "Mentioned in"),  # unknown, mentioned literally
    ],
)
def test_coverage_rules(indexed, fake_llm, name, type_, coverage, reason):
    topic = assess_coverage(indexed, fake_llm, Topic(name=name, type=type_), _skill_index(indexed))
    assert topic.coverage == coverage
    assert reason in topic.reason
    assert bool(topic.evidence_projects) == (coverage != "none")


# ---------- Whole analysis via the API ----------


def test_analyse_role_session(make_api_client, indexed):
    llm = FakeLLM(reply=topics_reply("PostgreSQL", "Kafka", "GraphQL"))
    client = make_api_client(llm)
    created = client.post(
        "/prep/sessions", json={"kind": "role", "role": "Backend Engineer"}
    ).json()

    body = client.post(f"/prep/sessions/{created['id']}/analyse").json()
    coverage = {r["name"]: r["coverage"] for r in body["requirements"]}
    assert coverage == {"PostgreSQL": "strong", "Kafka": "none", "GraphQL": "none"}


def test_analyse_project_session_needs_no_model(make_api_client, indexed):
    llm = FakeLLM(reply="should not be called")
    client = make_api_client(llm)
    created = client.post(
        "/prep/sessions", json={"kind": "project", "project_id": "proj-webhook-delivery"}
    ).json()

    body = client.post(f"/prep/sessions/{created['id']}/analyse").json()
    names = [r["name"] for r in body["requirements"]]
    assert names[0] == "Architecture" and len(names) == 8
    coverage = {r["name"]: r["coverage"] for r in body["requirements"]}
    assert coverage["Key decisions and trade-offs"] == "strong"  # the project records decisions
    assert llm.chat_calls == []


def test_analyse_jd_stores_extracted_role(make_api_client, indexed):
    llm = FakeLLM(
        reply=json.dumps(
            {
                "role": "Backend Engineer",
                "experience_level": None,
                "required": [{"name": "Python", "type": "technology"}],
                "nice_to_have": [],
            }
        )
    )
    client = make_api_client(llm)
    jd = "Backend Engineer. " + "We are hiring a Python engineer to build reliable APIs. " * 2
    created = client.post("/prep/sessions", json={"kind": "jd", "jd_text": jd}).json()
    body = client.post(f"/prep/sessions/{created['id']}/analyse").json()
    assert body["inputs"]["extracted"]["role"] == "Backend Engineer"
    assert body["requirements"][0]["coverage"] == "strong"


def test_analyse_model_down(make_api_client, indexed):
    from app.llm import LLMUnavailableError

    class Down(FakeLLM):
        def chat(self, *a, **k):
            raise LLMUnavailableError("down")

    client = make_api_client(Down())
    created = client.post("/prep/sessions", json={"kind": "role", "role": "SDE"}).json()
    assert client.post(f"/prep/sessions/{created['id']}/analyse").status_code == 503
    assert db.Coverage  # sanity import use


@pytest.mark.parametrize(
    "name, coverage",
    [
        ("Python fundamentals", "strong"),  # filler word stripped -> skill
        ("Distributed systems", "strong"),  # vocabulary -> System Design + Reliability projects
        ("Caching", "partial"),  # vocabulary -> Redis, which was only used: not hands-on
        ("Message queues", "none"),  # sample data has no queue skills mapped
    ],
)
def test_vocabulary_and_filler_words(indexed, fake_llm, name, coverage):
    topic = assess_coverage(
        indexed, fake_llm, Topic(name=name, type="concept"), _skill_index(indexed)
    )
    assert topic.coverage == coverage, topic.reason
