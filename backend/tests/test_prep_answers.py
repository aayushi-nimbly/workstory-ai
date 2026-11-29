import json

import pytest

from app.db import models as db
from app.services.embedding import embed_pending
from app.services.importer import import_experience
from app.services.prep_answers import AnswerGenerationError, answer_question
from tests.fakes import FakeLLM
from tests.test_importer import SAMPLE_PATH


@pytest.fixture
def indexed(db_session, fake_llm):
    import_experience(db_session, SAMPLE_PATH.read_bytes())
    embed_pending(db_session, fake_llm)
    return db_session


def make_question(session, *, kind="role", topic="PostgreSQL", coverage="strong", related=None):
    inputs = {"project_id": "proj-webhook-delivery"} if kind == "project" else {"role": "Backend"}
    prep = db.PrepSession(kind=kind, title="t", inputs=inputs, status="ready")
    session.add(prep)
    session.flush()
    q = db.PrepQuestion(
        session_id=prep.id,
        position=0,
        topic=topic,
        question=f"How did you use {topic} for a job queue?",
        coverage=coverage,
        related_project_ids=related or [],
    )
    session.add(q)
    session.commit()
    return q


def reply(answer, support="direct", cited=("E1",), concepts=("Locking", "Outbox")):
    return json.dumps(
        {
            "answer": answer,
            "explanation": "Row locks let workers claim jobs safely.",
            "concepts_to_study": list(concepts),
            "support": support,
            "cited": list(cited),
        }
    )


def by_prompt(evidence_reply, knowledge_reply):
    def choose(messages):
        return (
            knowledge_reply if "no recorded experience" in messages[0].content else evidence_reply
        )

    return FakeLLM(reply=choose)


# ---------- Labels ----------


def test_experience_backed_when_direct_and_strong(indexed):
    q = make_question(indexed, related=["proj-webhook-delivery"])
    llm = FakeLLM(reply=reply("I used SKIP LOCKED to claim jobs [E1]."))
    answer = answer_question(indexed, llm, q)

    assert answer.label == "experience_backed"
    assert answer.answer == "I used SKIP LOCKED to claim jobs [1]."
    assert answer.citations[0]["number"] == 1
    assert answer.citations[0]["project_id"]
    assert answer.concepts_to_study == ["Locking", "Outbox"]
    assert answer.explanation.startswith("Row locks")


def test_related_projects_searched_first(indexed):
    q = make_question(indexed, related=["proj-carrier-rates-service"])
    llm = FakeLLM(reply=reply("x [E1]."))
    answer_question(indexed, llm, q)
    evidence = llm.chat_calls[0]["messages"][1].content
    first_block = evidence.split("[E2]")[0]
    assert "Carrier rate aggregation service" in first_block


@pytest.mark.parametrize(
    "support, coverage, expected",
    [
        ("partial", "strong", "partially_backed"),  # model says only related
        ("direct", "partial", "partially_backed"),  # topic only partly covered
    ],
)
def test_partially_backed(indexed, support, coverage, expected):
    q = make_question(indexed, coverage=coverage)
    answer = answer_question(indexed, FakeLLM(reply=reply("I did x [E1].", support=support)), q)
    assert answer.label == expected


def test_deep_dive_direct_is_experience_backed_even_if_angle_partial(indexed):
    q = make_question(indexed, kind="project", topic="Reliability", coverage="partial")
    answer = answer_question(indexed, FakeLLM(reply=reply("I added retries [E1].")), q)
    assert answer.label == "experience_backed"


def test_no_evidence_support_falls_back_to_knowledge_answer(indexed):
    q = make_question(indexed, topic="Kubernetes", coverage="none")
    llm = by_prompt(
        reply("Not in the evidence.", support="none", cited=()),
        reply("I would run the queue workers as a Deployment.", support="none", cited=()),
    )
    answer = answer_question(indexed, llm, q)
    assert answer.label == "knowledge_based"
    assert answer.answer.startswith("I would run")
    assert answer.citations == []


def test_uncited_claim_is_not_trusted(indexed):
    q = make_question(indexed)
    llm = by_prompt(
        reply("I built it all.", support="direct", cited=()),
        reply("I would use row-level locking.", support="none", cited=()),
    )
    assert answer_question(indexed, llm, q).label == "knowledge_based"


def test_knowledge_answer_claiming_experience_is_rejected(indexed):
    q = make_question(indexed, topic="Kubernetes", coverage="none")
    llm = by_prompt(
        reply("Nothing relevant.", support="none", cited=()),
        reply("In my project I implemented Kubernetes autoscaling.", support="none", cited=()),
    )
    with pytest.raises(AnswerGenerationError):
        answer_question(indexed, llm, q)


# ---------- Caching ----------


def test_answer_is_cached_and_can_be_regenerated(indexed):
    q = make_question(indexed)
    first = FakeLLM(reply=reply("First [E1]."))
    answer_question(indexed, first, q)

    unused = FakeLLM(reply=reply("Second [E1]."))
    assert answer_question(indexed, unused, q).answer == "First [1]."
    assert unused.chat_calls == []

    assert answer_question(indexed, unused, q, regenerate=True).answer == "Second [1]."


# ---------- API ----------


def test_answer_api(make_api_client, indexed):
    q = make_question(indexed, related=["proj-webhook-delivery"])
    client = make_api_client(FakeLLM(reply=reply("I used SKIP LOCKED [E1].")))

    assert client.get(f"/prep/questions/{q.id}/answer").status_code == 404
    body = client.post(f"/prep/questions/{q.id}/answer").json()
    assert body["label"] == "experience_backed"
    assert body["citations"][0]["number"] == 1
    assert client.get(f"/prep/questions/{q.id}/answer").json()["answer"] == body["answer"]

    session_body = client.get(f"/prep/sessions/{q.session_id}").json()
    assert session_body["questions"][0]["has_answer"] is True


def test_answer_api_errors(make_api_client, indexed):
    from app.llm import LLMUnavailableError

    assert make_api_client().post("/prep/questions/999/answer").status_code == 404

    class Down(FakeLLM):
        def chat(self, *a, **k):
            raise LLMUnavailableError("down")

    q = make_question(indexed)
    assert make_api_client(Down()).post(f"/prep/questions/{q.id}/answer").status_code == 503


def test_citations_must_appear_in_the_text(indexed):
    q = make_question(indexed)
    # Conceptual answer, but the model lists evidence it never uses.
    llm = FakeLLM(
        reply=reply("I would use a TTL cache with invalidation on writes.", cited=("E1", "E2"))
    )
    answer = answer_question(indexed, llm, q)
    assert answer.label == "knowledge_based"
    assert answer.citations == []
    assert answer.answer.startswith("I would use")
    assert len(llm.chat_calls) == 1  # no rewrite needed: it makes no experience claim


def test_uncited_experience_claim_is_rewritten(indexed):
    q = make_question(indexed)
    llm = by_prompt(
        reply("I implemented a cache for this.", cited=("E1",)),  # claim, but no [E1] in text
        reply("I would add a read-through cache.", support="none", cited=()),
    )
    answer = answer_question(indexed, llm, q)
    assert answer.label == "knowledge_based"
    assert answer.answer == "I would add a read-through cache."


def test_deep_dive_always_searches_the_chosen_project(indexed):
    # No related projects on the question itself, but it belongs to a deep-dive session.
    q = make_question(indexed, kind="project", topic="Challenges and failures", related=[])
    llm = FakeLLM(reply=reply("I used SKIP LOCKED [E1]."))
    answer_question(indexed, llm, q)
    evidence = llm.chat_calls[0]["messages"][1].content
    first_block = evidence.split("[E2]")[0]
    assert "Reliable webhook delivery with retries" in first_block


def test_missing_markers_kept_when_answer_describes_cited_work(indexed):
    q = make_question(indexed, related=["proj-webhook-delivery"])
    # No [E1] in the text, but it describes the engineer's work using the evidence's own words.
    llm = FakeLLM(
        reply=reply(
            "I implemented the retry worker with exponential backoff and jitter, and added the "
            "dead-letter table and an internal endpoint to replay failed deliveries.",
            cited=("E1", "E2", "E3"),
        )
    )
    answer = answer_question(indexed, llm, q)
    assert answer.label == "experience_backed"
    assert answer.citations
    assert answer.answer.endswith("]")


def test_evidence_overlap_measures_shared_words(indexed):
    from app.services.prep_answers import evidence_overlap
    from app.services.retrieval import search
    from tests.fakes import FakeLLM as Fake

    hits = search(indexed, Fake(), "retry worker backoff", limit=3).hits

    class C:
        def __init__(self, hit):
            self.hit = hit

    cited = [C(h) for h in hits]
    assert (
        evidence_overlap("Unrelated words about kubernetes clusters and helm charts.", cited) < 0.35
    )


def test_no_coverage_topics_skip_evidence_entirely(indexed):
    q = make_question(indexed, topic="Rust", coverage="none")
    llm = by_prompt(
        reply("I used TypeScript, which is related [E1].", support="partial"),
        reply("I would explain ownership and borrowing.", support="none", cited=()),
    )
    answer = answer_question(indexed, llm, q)
    assert answer.label == "knowledge_based"
    assert len(llm.chat_calls) == 1  # only the knowledge prompt was used
    assert "no recorded experience" in llm.chat_calls[0]["messages"][0].content


def test_deep_dive_citing_its_project_is_experience_even_if_partial(indexed):
    q = make_question(indexed, kind="project", topic="Challenges", coverage="partial")
    llm = FakeLLM(reply=reply("I capped retries [E1].", support="partial"))
    assert answer_question(indexed, llm, q).label == "experience_backed"
