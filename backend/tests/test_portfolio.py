import json

import pytest

from app.services.assistant import INSUFFICIENT, Support, ask
from app.services.embedding import embed_pending
from app.services.importer import import_experience
from app.services.portfolio import build_portfolio, is_portfolio_question
from tests.fakes import FakeLLM
from tests.test_importer import SAMPLE_PATH


def reply(answer, cited, support="direct"):
    return json.dumps({"answer": answer, "support": support, "cited": cited, "limitations": None})


@pytest.mark.parametrize(
    "question",
    [
        "What is my most complex project?",
        "What's the biggest thing I've built?",
        "List all my backend projects",
        "Which projects used PostgreSQL?",
        "My hardest work other than the webhook project?",
        "Give me my top 3 projects",
        "Summarise my experience",
        "How many projects involved AI?",
    ],
)
def test_portfolio_questions_detected(question):
    assert is_portfolio_question(question)


@pytest.mark.parametrize(
    "question",
    [
        "Have I implemented retry mechanisms?",
        "Have I used Kafka?",
        "How did I avoid downtime during the migration?",
        "Tell me about the webhook project",
    ],
)
def test_specific_questions_use_search(question):
    assert not is_portfolio_question(question)


@pytest.fixture
def indexed(db_session, fake_llm):
    import_experience(db_session, SAMPLE_PATH.read_bytes())
    embed_pending(db_session, fake_llm)
    return db_session


def test_portfolio_lists_every_project_most_complex_first(indexed):
    hits, listing = build_portfolio(indexed)
    assert len(hits) == 6
    assert listing.count("[P") == 6
    first = listing.split("\n")[0]
    assert first.startswith("[P1] ")
    assert "complexity high" in listing.split("[P2]")[0]
    assert "skills:" in listing and "PRs," in listing
    assert all(h.chunk.chunk_type == "overview" for h in hits)


def test_portfolio_answer_cites_projects(indexed):
    llm = FakeLLM(reply=reply("Your most complex is [P2], then [P1].", ["P2", "P1"]))
    result = ask(indexed, llm, "What is my most complex project?")

    assert result.mode == "portfolio"
    assert result.answer == "Your most complex is [1], then [2]."
    hits, _ = build_portfolio(indexed)
    assert [c.hit.chunk.project_id for c in result.citations] == [
        hits[1].chunk.project_id,
        hits[0].chunk.project_id,
    ]
    system, user = llm.chat_calls[0]["messages"]
    assert "Respect exclusions" in system.content
    assert user.content.count("[P") == 6


def test_portfolio_unknown_labels_dropped(indexed):
    llm = FakeLLM(reply=reply("Real [P1]. Fake [P99]. Wrong kind [E1].", ["P1", "P99", "E1"]))
    result = ask(indexed, llm, "List all my projects")
    assert result.answer == "Real [1]. Fake. Wrong kind."
    assert len(result.citations) == 1


def test_portfolio_without_citations_is_rejected(indexed):
    llm = FakeLLM(reply=reply("Your best project is a secret one.", []))
    result = ask(indexed, llm, "What is my best project?")
    assert result.answer == INSUFFICIENT
    assert result.support == Support.none


def test_specific_question_still_uses_search(indexed):
    llm = FakeLLM(reply=reply("Backoff [E1].", ["E1"]))
    result = ask(indexed, llm, "Have I implemented retries with backoff?")
    assert result.mode == "evidence"
    assert "Evidence:" in llm.chat_calls[0]["messages"][1].content


def test_ask_api_reports_mode(make_api_client, indexed):
    llm = FakeLLM(reply=reply("Top: [P1].", ["P1"]))
    body = (
        make_api_client(llm)
        .post("/assistant/ask", json={"question": "What is my most complex project?"})
        .json()
    )
    assert body["mode"] == "portfolio"
    assert body["citations"][0]["chunk_type"] == "overview"


@pytest.mark.parametrize(
    "question, expected",
    [
        ("most complex other than daily digest", [{"daily", "digest"}]),
        ("biggest work except the webhook project?", [{"webhook"}]),
        ("hardest apart from my tracking migration", [{"tracking", "migration"}]),
        ("what is my most complex project", []),
    ],
)
def test_excluded_terms(question, expected):
    from app.services.portfolio import excluded_terms

    assert excluded_terms(question) == expected


def test_exclusion_removes_project_before_the_model_sees_it(indexed):
    hits, listing = build_portfolio(
        indexed, "Most complex project other than the webhook delivery?"
    )
    assert "proj-webhook-delivery" not in {h.chunk.project_id for h in hits}
    assert "Excluded as requested: Reliable webhook delivery with retries." in listing
    # One high-complexity project is left, so medium ones are added to make a useful list.
    assert len(hits) == 5


def test_complexity_questions_show_only_complex_projects(indexed):
    hits, listing = build_portfolio(indexed, "What are my most challenging projects?")
    # Sample has 2 high projects; fewer than 3 means medium ones are added too.
    assert {h.chunk.project_id for h in hits} >= {
        "proj-tracking-postgres-migration",
        "proj-webhook-delivery",
    }
    assert "Showing only the" in listing
    assert "complexity low" not in listing


@pytest.mark.parametrize(
    "question",
    ["what all complex projects i have worked on", "all my backend work", "complex projects?"],
)
def test_more_portfolio_phrasings(question):
    assert is_portfolio_question(question)


def test_topic_filter_by_category_and_skill(indexed):
    hits, listing = build_portfolio(indexed, "Which of my projects involved AI or LLMs?")
    assert [h.chunk.project_id for h in hits] == ["proj-support-docs-assistant"]
    assert "Showing projects tagged with:" in listing

    hits, _ = build_portfolio(indexed, "Which projects used Postgres?")  # alias
    assert {h.chunk.project_id for h in hits} == {
        "proj-tracking-postgres-migration",
        "proj-webhook-delivery",
        "proj-shipment-search-performance",
    }


def test_no_topic_keeps_everything(indexed):
    hits, _ = build_portfolio(indexed, "List all my projects")
    assert len(hits) == 6
