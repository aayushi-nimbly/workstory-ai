import pytest

from app.services.vocabulary import normalise, targets_for


@pytest.mark.parametrize(
    "phrase, expected",
    [
        ("Python fundamentals", "python"),
        ("Security best practices", "security"),
        ("Cloud platforms", "cloud"),
        ("Kafka", "kafka"),
    ],
)
def test_normalise(phrase, expected):
    assert normalise(phrase) == expected


def test_targets_for_terms():
    assert "category:System Design" in targets_for("Distributed systems")
    assert targets_for("Message queues (Kafka or RabbitMQ)")[0] == "skill:Google Cloud Pub/Sub"
    assert targets_for("Infrastructure as Code") == ["skill:Terraform"]
    assert "skill-prefix:AWS" in targets_for("AWS or GCP")
    assert "skill-prefix:Google Cloud" in targets_for("AWS or GCP")


def test_no_partial_word_matches():
    assert targets_for("Rails") == []  # "ai" inside a word must not match
    assert targets_for("Kubernetes") == []
