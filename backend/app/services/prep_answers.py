"""Answers for interview questions, grounded in the engineer's own evidence.

The label is decided from the evidence, not taken from the model:
- experience_backed: valid citations, direct support, and the topic is covered strongly
  (or it is a deep-dive into the engineer's own project);
- partially_backed: cited evidence that is only related, or partial coverage;
- knowledge_based: no usable evidence. The answer is then written as a conceptual answer
  and must not claim personal experience.

Answers are cached: the first "View Answer" generates and stores one.
"""

import json
import logging
import re
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.db import models as db
from app.llm import ChatMessage, LLMProvider
from app.services.assistant import Support, _ground, format_evidence
from app.services.retrieval import SearchFilters, SearchHit, SearchMode, search

logger = logging.getLogger(__name__)

EVIDENCE_LIMIT = 8
RELATED_LIMIT = 6

EVIDENCE_PROMPT = """\
You are helping an engineer prepare an answer to an interview question. Write the answer the \
engineer would say, in first person ("I designed ..."), using ONLY the evidence below for \
anything about their own work.

Rules:
1. Every claim about the engineer's own work must come from the evidence and be followed by \
its label, e.g. [E2]. Never invent projects, numbers, decisions or outcomes.
2. If the question assumes something the evidence does not show, do not pretend it happened: \
say what the evidence does show, then answer the rest conceptually ("I would ...").
3. Be interview-ready and concise: 3-5 sentences, concrete, with the reasoning and one trade-off.
4. "explanation": 2-4 sentences explaining the underlying technical concept.
5. "concepts_to_study": 3-5 short concepts worth revising for this question.
6. "support": "direct" if the evidence directly shows the engineer did what is asked, \
"partial" if only related, "none" if the evidence is not relevant (then cite nothing)."""

KNOWLEDGE_PROMPT = """\
You are helping an engineer prepare an answer to an interview question on a topic they have \
no recorded experience with. Write a strong conceptual answer in first person, describing \
what they WOULD do and why ("I would ...", "A good approach is ...").

Rules:
1. Never claim personal experience: no "I implemented", "I built", "in my project", "at my \
company", "we used".
2. Be interview-ready and concise: 3-5 sentences, concrete, with one trade-off.
3. "explanation": 2-4 sentences explaining the underlying technical concept.
4. "concepts_to_study": 3-5 short concepts worth revising for this question.
Set "support" to "none" and "cited" to []."""

SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "explanation": {"type": "string"},
        "concepts_to_study": {"type": "array", "items": {"type": "string"}},
        "support": {"type": "string", "enum": [s.value for s in Support]},
        "cited": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["answer", "explanation", "concepts_to_study", "support", "cited"],
}

# Phrases that claim personal experience; forbidden in knowledge-based answers.
_EXPERIENCE_CLAIM = re.compile(
    r"\b(I|we)\s+(implemented|built|designed|developed|created|shipped|migrated|used|wrote)\b"
    r"|\bin my (project|work|team|company|role)\b|\bat my (company|job|work)\b",
    re.IGNORECASE,
)
_LEAK = re.compile(r"<[^>]*>|\bProject (Alpha|Beta|Gamma)\b", re.IGNORECASE)


# Share of the answer's content words that must appear in the cited evidence for
# citations without in-text markers to count. Measured: a correct answer describing the
# cited work scored 0.30 (it adds general explanation); a conceptual answer with
# decorative citations 0.03; an unrelated answer 0.07.
MIN_OVERLAP = 0.20
_STOPWORDS = {
    "the",
    "a",
    "an",
    "and",
    "or",
    "to",
    "of",
    "in",
    "on",
    "for",
    "with",
    "was",
    "were",
    "is",
    "are",
    "be",
    "by",
    "it",
    "this",
    "that",
    "as",
    "at",
    "from",
    "i",
    "my",
    "we",
    "our",
    "which",
    "so",
    "but",
    "not",
    "had",
    "have",
    "has",
    "would",
    "could",
    "also",
    "then",
    "than",
    "into",
}


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", text.lower()) if w not in _STOPWORDS}


def evidence_overlap(answer: str, citations: list) -> float:
    """Share of the answer's content words that appear in the cited evidence."""
    words = _content_words(answer)
    if not words:
        return 0.0
    evidence = set().union(*(_content_words(c.hit.chunk.content) for c in citations))
    return len(words & evidence) / len(words)


class AnswerGenerationError(RuntimeError):
    pass


@dataclass
class _Draft:
    answer: str
    explanation: str
    concepts: list[str]
    support: Support
    citations: list


def gather_evidence(
    session: Session, llm: LLMProvider, question: db.PrepQuestion
) -> list[SearchHit]:
    """Evidence from the question's related projects first, then a general search."""
    query = f"{question.topic}: {question.question}"
    hits: list[SearchHit] = []
    project_ids = list(question.related_project_ids)
    if question.session.kind == db.PrepKind.project:
        # In a deep-dive every question is about the chosen project.
        project_ids = [question.session.inputs["project_id"]]
    if project_ids:
        filters = SearchFilters(project_ids=project_ids)
        hits += search(
            session, llm, query, mode=SearchMode.hybrid, filters=filters, limit=RELATED_LIMIT
        ).hits
    seen = {h.chunk.id for h in hits}
    for hit in search(session, llm, query, mode=SearchMode.hybrid, limit=EVIDENCE_LIMIT).hits:
        if hit.chunk.id not in seen and len(hits) < EVIDENCE_LIMIT:
            hits.append(hit)
            seen.add(hit.chunk.id)
    return hits


def _chat(llm: LLMProvider, system: str, user: str) -> dict | None:
    messages = [ChatMessage("system", system), ChatMessage("user", user)]
    for attempt in (1, 2):
        reply = llm.chat(messages, json_schema=SCHEMA)
        try:
            match = re.search(r"\{.*\}", reply, re.DOTALL)
            data = json.loads(match.group(0) if match else reply)
            if not isinstance(data.get("answer"), str) or not data["answer"].strip():
                raise ValueError("empty answer")
            if _LEAK.search(data["answer"]):
                raise ValueError("placeholder text in answer")
            return data
        except (ValueError, json.JSONDecodeError, AttributeError) as exc:
            logger.warning("Unusable answer reply (attempt %s): %s", attempt, exc)
    return None


def _concepts(data: dict) -> list[str]:
    return [str(c).strip() for c in data.get("concepts_to_study") or [] if str(c).strip()][:5]


def _evidence_draft(
    llm: LLMProvider, question: db.PrepQuestion, hits: list[SearchHit]
) -> _Draft | None:
    user = (
        f"Evidence:\n\n{format_evidence(hits)}\n\n"
        f"Topic: {question.topic}\nInterview question: {question.question}"
    )
    data = _chat(llm, EVIDENCE_PROMPT, user)
    if data is None:
        return None
    text, support, citations, _ = _ground(data, hits)
    inline = [c for c in citations if f"[{c.number}]" in text]
    if inline:
        citations = inline
    elif (
        citations
        and _EXPERIENCE_CLAIM.search(text)
        and evidence_overlap(text, citations) >= MIN_OVERLAP
    ):
        # The model described the engineer's work and listed matching evidence but forgot the
        # in-text markers: keep the citations and add the markers at the end.
        text = text.rstrip() + " " + "".join(f"[{c.number}]" for c in citations)
    else:
        # A "cited" list with a conceptual answer (or unrelated text) is decoration, not support.
        citations = []
    return _Draft(
        text, str(data.get("explanation") or "").strip(), _concepts(data), support, citations
    )


def _knowledge_draft(llm: LLMProvider, question: db.PrepQuestion) -> _Draft:
    user = f"Topic: {question.topic}\nInterview question: {question.question}"
    for _ in range(2):
        data = _chat(llm, KNOWLEDGE_PROMPT, user)
        if data is None:
            break
        if not _EXPERIENCE_CLAIM.search(data["answer"]):
            return _Draft(
                data["answer"].strip(),
                str(data.get("explanation") or "").strip(),
                _concepts(data),
                Support.none,
                [],
            )
        logger.warning("Knowledge-based answer claimed experience; retrying")
    raise AnswerGenerationError("the model did not return a usable answer")


def decide_label(draft: _Draft, question: db.PrepQuestion, is_deep_dive: bool) -> db.AnswerLabel:
    if not draft.citations or draft.support == Support.none:
        return db.AnswerLabel.knowledge_based
    if is_deep_dive:
        # A deep-dive is about the chosen project; an answer built from its own record is
        # the engineer's experience.
        project_id = question.session.inputs.get("project_id")
        if any(c.hit.chunk.project_id == project_id for c in draft.citations):
            return db.AnswerLabel.experience_backed
    if draft.support == Support.direct and question.coverage == db.Coverage.strong.value:
        return db.AnswerLabel.experience_backed
    return db.AnswerLabel.partially_backed


def answer_question(
    session: Session,
    llm: LLMProvider,
    question: db.PrepQuestion,
    *,
    regenerate: bool = False,
    commit: bool = True,
) -> db.PrepAnswer:
    if question.answer is not None and not regenerate:
        return question.answer

    is_deep_dive = question.session.kind == db.PrepKind.project
    no_coverage = question.coverage == db.Coverage.none.value and not is_deep_dive
    # Coverage was measured from skills, categories and evidence when topics were analysed.
    # A topic with none gets a conceptual answer: loosely related search hits ("TypeScript"
    # for a Rust question) must not turn into implied experience.
    hits = [] if no_coverage else gather_evidence(session, llm, question)
    draft = _evidence_draft(llm, question, hits) if hits else None
    uncited = draft is not None and not draft.citations and draft.support != Support.none
    if (
        draft is None
        or draft.support == Support.none
        or (uncited and _EXPERIENCE_CLAIM.search(draft.answer))
    ):
        # Nothing supports an answer about the engineer's own work (or it claims experience
        # without citing anything): write a proper conceptual answer instead.
        draft = _knowledge_draft(llm, question)

    label = decide_label(draft, question, is_deep_dive)
    citations = [
        {
            "number": c.number,
            "chunk_id": c.hit.chunk.id,
            "project_id": c.hit.chunk.project_id,
            "project_name": c.hit.project_name,
            "title": c.hit.chunk.title,
        }
        for c in draft.citations
    ]

    if question.answer is not None:
        session.delete(question.answer)
        session.flush()
    answer = db.PrepAnswer(
        question_id=question.id,
        label=label.value,
        answer=draft.answer,
        explanation=draft.explanation or None,
        citations=citations,
        concepts_to_study=draft.concepts,
        model=getattr(llm, "chat_model", None),
    )
    session.add(answer)
    if commit:
        session.commit()
        session.refresh(question)
    else:
        session.flush()
    return answer
