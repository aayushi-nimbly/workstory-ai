import json

import pytest
from sqlalchemy import func, select

from app.db import models as db
from app.evaluation_prep import PrepCase, load_cases, render, run_case
from app.services.embedding import embed_pending
from app.services.importer import import_experience
from tests.fakes import FakeLLM
from tests.test_importer import SAMPLE_PATH

CASES_PATH = SAMPLE_PATH.parent / "eval-prep-questions.json"


@pytest.fixture
def indexed(db_session, fake_llm):
    import_experience(db_session, SAMPLE_PATH.read_bytes())
    embed_pending(db_session, fake_llm)
    return db_session


def reply(answer, support="direct", cited=("E1",)):
    return json.dumps(
        {
            "answer": answer,
            "explanation": "x",
            "concepts_to_study": ["y"],
            "support": support,
            "cited": list(cited),
        }
    )


def test_sample_case_file_is_valid():
    cases = load_cases(CASES_PATH)
    assert any(c.allowed_labels == ["knowledge_based"] for c in cases)
    assert any(c.kind == "project" for c in cases)


@pytest.mark.parametrize(
    "item, message",
    [
        ({"id": "a", "question": "q", "topic": "t", "allowed_labels": ["guess"]}, "allowed_labels"),
        (
            {
                "id": "a",
                "question": "q",
                "topic": "t",
                "allowed_labels": ["knowledge_based"],
                "kind": "project",
            },
            "project_id",
        ),
    ],
)
def test_invalid_case_files(tmp_path, item, message):
    path = tmp_path / "c.json"
    path.write_text(json.dumps([item]))
    with pytest.raises(ValueError, match=message):
        load_cases(path)


def test_run_case_leaves_no_rows_behind(indexed):
    case = PrepCase(
        id="a1",
        question="How did you claim jobs safely?",
        topic="PostgreSQL",
        coverage="strong",
        related_project_ids=["proj-webhook-delivery"],
        allowed_labels=["experience_backed"],
    )
    result = run_case(indexed, FakeLLM(reply=reply("I used SKIP LOCKED [E1].")), case)
    assert result.passed and result.label == "experience_backed"
    assert indexed.scalar(select(func.count()).select_from(db.PrepSession)) == 0
    assert indexed.scalar(select(func.count()).select_from(db.PrepAnswer)) == 0


def test_false_experience_claim_is_counted(indexed):
    case = PrepCase(
        id="k1",
        question="How do Kafka consumer groups rebalance?",
        topic="Kafka",
        coverage="strong",  # wrong on purpose so the fake answer is accepted as experience
        allowed_labels=["knowledge_based"],
    )
    result = run_case(indexed, FakeLLM(reply=reply("I used webhooks [E1].")), case)
    assert result.false_experience_claim
    report = render([result], "cases.json")
    assert (
        "| False experience claims (no-experience questions answered as experience) | 1 / 1 |"
        in report
    )
    assert "**k1**" in report
