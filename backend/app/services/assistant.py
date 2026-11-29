"""Answer questions about the engineer's experience, grounded in retrieved evidence.

Flow: hybrid search -> label evidence E1..En -> LLM answers with JSON output ->
validate citations -> renumber them [1], [2], ... for display.

The model is never trusted blindly: citations to labels that weren't provided
are dropped, and an answer that claims support but cites nothing valid is
replaced with an "insufficient evidence" reply.
"""

import json
import logging
import re
import time
from dataclasses import dataclass, field
from enum import StrEnum

from sqlalchemy.orm import Session

from app.llm import ChatMessage, LLMProvider
from app.services.portfolio import (
    is_broad_question,
    is_list_question,
    is_portfolio_question,
    list_answer,
    portfolio_context,
)
from app.services.retrieval import SearchFilters, SearchHit, SearchMode, search
from app.services.tags import resolve_tags

logger = logging.getLogger(__name__)

TOP_K = 8
INSUFFICIENT = "I couldn't find enough evidence in your experience to answer that."


class Support(StrEnum):
    direct = "direct"  # the evidence directly answers the question
    partial = "partial"  # related evidence, but not exactly what was asked
    none = "none"  # nothing relevant


SYSTEM_PROMPT = """\
You answer questions about one software engineer's work experience. The user is that engineer, \
so address them as "you". Use ONLY the evidence provided.

Rules:
1. Every fact must come from the evidence. Never add projects, technologies, metrics, numbers \
or outcomes that are not written in the evidence.
2. Write a complete answer of 2-5 sentences (or a short bullet list for several projects). \
Name the project(s) and say concretely what was done. Never answer with just "Yes" or "No".
3. Put the evidence label after each claim, e.g. [E2] or [E1][E4].
4. How directly a skill was used matters. "implemented"/"collaborated" = hands-on. \
"modified"/"used" = worked with something that already existed. "discussed"/"mentioned" = \
NOT hands-on: say clearly it was only discussed or mentioned, and set support to "partial".
5. If evidence marks a project as low confidence or unverified, say so in "limitations".
6. If the evidence does not show the experience asked about, set support to "none", cite \
nothing, and answer: "There isn't enough evidence in your experience to answer this." \
Never use general knowledge.

support says whether the evidence shows the engineer HAS the experience asked about: \
"direct" = yes, hands-on work; "partial" = related work, or only discussed/used; \
"none" = no such experience in the evidence (always "none" when the answer is no).

Example format (the project here is fictional; never reuse its details):
{"answer": "Yes. In Project Alpha you implemented a caching layer in front of the orders API \\
and added cache invalidation on writes [E2][E3]. Redis was only mentioned as an option, not \\
used [E1].", \\
"support": "direct", "cited": ["E2", "E3", "E1"], "limitations": null}"""

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {
            "type": "string",
            "description": "2-5 sentence answer with [E#] labels after each claim",
        },
        "support": {"type": "string", "enum": [s.value for s in Support]},
        "cited": {"type": "array", "items": {"type": "string"}},
        "limitations": {"type": ["string", "null"]},
    },
    "required": ["answer", "support", "cited", "limitations"],
}

PORTFOLIO_PROMPT = """\
You answer questions about one software engineer's whole portfolio. The user is that engineer, \
so address them as "you". Below is a list of ALL their projects, each labelled [P1], [P2], ... \
Use ONLY this list.

Rules:
1. Compare across all listed projects when the question asks for the most, biggest, best, \
all, or which projects. Do not stop at the first match.
2. "complexity" reflects how hard the problem was, explained by its reason. Judge difficulty \
from complexity and the reason, never from the number of PRs.
3. Respect exclusions: if the question says "other than", "except" or "apart from" a project, \
never pick, list or cite that project.
4. Always write each project's exact name from the list, followed by its label, \
e.g. "<name> [P3]". Never refer to a project by its label alone.
5. Answer shapes (fill the <...> parts from the list):
   - "most / biggest / hardest" questions: "Your most complex project is <name> [P#]: \
<its complexity reason in your own words>." Then up to two runners-up, one sentence each.
   - list / "which" / "all" questions: one line per matching project, \
"- <name> [P#]: <one short phrase on why it matches>". Include every matching project.
6. Mention low confidence where relevant. Never add facts that are not in the list.
7. If nothing in the list matches, set support to "none" and say so.

support: "direct" = the list answers the question; "partial" = only loosely; "none" = no match.

Reply format (placeholders in <angle brackets>, replace them with real content from the list):
{"answer": "<sentences naming each real project exactly as listed, each followed by its \\
label>", "support": "direct", "cited": ["<label>", "<label>"], "limitations": null}"""

# Placeholder or example wording that must never reach a user.
_TEMPLATE_LEAK = re.compile(r"<[^>]*>|\bProject (Alpha|Beta|Gamma)\b", re.IGNORECASE)

_LABEL = re.compile(r"\[([EP]\d+)\]")
_NEGATIVE_ANSWER = re.compile(r"^\s*no\b", re.IGNORECASE)


@dataclass
class Citation:
    number: int
    hit: SearchHit


@dataclass
class Answer:
    question: str
    answer: str
    support: Support
    limitations: str | None
    citations: list[Citation]
    retrieved: list[SearchHit] = field(default_factory=list)
    took_ms: float = 0.0
    search_warning: str | None = None
    mode: str = "evidence"  # "evidence" (search) or "portfolio" (all projects compared)


def format_evidence(hits: list[SearchHit]) -> str:
    blocks = []
    for i, hit in enumerate(hits, start=1):
        blocks.append(f"[E{i}] {hit.chunk.title}\n{hit.chunk.content}")
    return "\n\n".join(blocks)


def _parse(reply: str) -> dict:
    """Parse the model's JSON, tolerating code fences or text around it."""
    cleaned = reply.strip()
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if match:
        cleaned = match.group(0)
    data = json.loads(cleaned)
    if not isinstance(data, dict) or not isinstance(data.get("answer"), str):
        raise ValueError("reply is missing 'answer'")
    return data


def _ask_model(llm: LLMProvider, system_prompt: str, user_content: str) -> dict | None:
    messages = [ChatMessage("system", system_prompt), ChatMessage("user", user_content)]
    for attempt in (1, 2):
        reply = llm.chat(messages, json_schema=ANSWER_SCHEMA)
        try:
            data = _parse(reply)
        except (ValueError, json.JSONDecodeError):
            logger.warning("Unparseable model reply (attempt %s): %.200s", attempt, reply)
            continue
        if _TEMPLATE_LEAK.search(data["answer"]):
            logger.warning("Model copied prompt placeholder text (attempt %s)", attempt)
            continue
        return data
    return None


def _ground(
    data: dict, hits: list[SearchHit], prefix: str = "E"
) -> tuple[str, Support, list[Citation], str | None]:
    """Validate citations against the provided evidence and renumber them."""
    valid = {f"{prefix}{i}" for i in range(1, len(hits) + 1)}
    answer_text = data["answer"].strip()

    # Order of first appearance in the text, then any extra labels listed in "cited".
    labels: list[str] = []
    for label in _LABEL.findall(answer_text) + [str(c) for c in data.get("cited") or []]:
        label = label.strip("[] ")
        if label in valid and label not in labels:
            labels.append(label)

    numbers = {label: n for n, label in enumerate(labels, start=1)}

    def renumber(match: re.Match) -> str:
        n = numbers.get(match.group(1))
        return f"[{n}]" if n else ""  # drop citations to evidence that doesn't exist

    answer_text = re.sub(r"\s+([.,;:])", r"\1", _LABEL.sub(renumber, answer_text)).strip()

    try:
        support = Support(data.get("support"))
    except ValueError:
        support = Support.partial if labels else Support.none

    limitations = data.get("limitations") or None
    if isinstance(limitations, str) and limitations.strip().lower() in {"null", "none", "n/a", ""}:
        limitations = None
    if support == Support.direct and _NEGATIVE_ANSWER.match(answer_text):
        # "No." with direct support means the model confused "answers the question" with
        # "has the experience". A plain no is never direct evidence of experience.
        logger.warning("Model answered no with direct support; treating as no evidence")
        return INSUFFICIENT, Support.none, [], limitations
    if support != Support.none and not labels:
        # A claim of support with nothing to back it up is not shown to the user.
        logger.warning("Model claimed %s support without valid citations", support)
        return INSUFFICIENT, Support.none, [], limitations

    citations = [Citation(number=numbers[label], hit=hits[int(label[1:]) - 1]) for label in labels]
    if support == Support.none:
        citations = []
    return answer_text, support, citations, limitations


def ask(
    session: Session,
    llm: LLMProvider,
    question: str,
    *,
    filters: SearchFilters | None = None,
    top_k: int = TOP_K,
) -> Answer:
    started = time.perf_counter()
    elapsed = lambda: round((time.perf_counter() - started) * 1000, 1)  # noqa: E731

    filtered = filters is not None and any(
        (filters.project_ids, filters.categories, filters.skills, filters.chunk_types)
    )
    broad_topic = (
        not filtered and is_broad_question(question) and bool(resolve_tags(session, question))
    )
    if not filtered and (is_portfolio_question(question) or broad_topic):
        context = portfolio_context(session, question)
        projects = context.hits
        if projects:

            def portfolio_answer(text, support, citations, limits) -> Answer:
                return Answer(
                    question=question,
                    answer=text,
                    support=support,
                    limitations=limits,
                    citations=citations,
                    retrieved=projects,
                    took_ms=elapsed(),
                    mode="portfolio",
                )

            if is_list_question(question) or (broad_topic and context.selection.topic_labels):
                # The code already selected the exact set; listing it needs no model.
                citations = [Citation(number=i, hit=h) for i, h in enumerate(projects, start=1)]
                return portfolio_answer(list_answer(context), Support.direct, citations, None)

            data = _ask_model(
                llm, PORTFOLIO_PROMPT, f"Projects:\n\n{context.listing}\n\nQuestion: {question}"
            )
            if data is None:
                return portfolio_answer(
                    INSUFFICIENT,
                    Support.none,
                    [],
                    "The model did not return a valid answer. Try again.",
                )
            return portfolio_answer(*_ground(data, projects, prefix="P"))

    result = search(session, llm, question, mode=SearchMode.hybrid, filters=filters, limit=top_k)
    hits = result.hits

    def done(text: str, support: Support, citations: list[Citation], limits: str | None) -> Answer:
        return Answer(
            question=question,
            answer=text,
            support=support,
            limitations=limits,
            citations=citations,
            retrieved=hits,
            took_ms=elapsed(),
            search_warning=result.warning,
        )

    if not hits:
        return done(INSUFFICIENT, Support.none, [], None)

    data = _ask_model(
        llm, SYSTEM_PROMPT, f"Evidence:\n\n{format_evidence(hits)}\n\nQuestion: {question}"
    )
    if data is None:
        return done(
            INSUFFICIENT, Support.none, [], "The model did not return a valid answer. Try again."
        )
    answer = done(*_ground(data, hits))
    if answer.support == Support.none and not filtered:
        # Safety net: search found nothing usable, but the question names one of the
        # engineer's skills or categories, so list the projects tagged with it.
        # Only specific matches (a named skill, a vocabulary term) count here: a generic word
        # like "API" in "Have I built a GraphQL API?" must not list every API project.
        specific = resolve_tags(session, question).specific()
        context = portfolio_context(session, question, specific) if specific else None
        if context and context.selection.topic_labels and context.hits:
            citations = [Citation(number=i, hit=h) for i, h in enumerate(context.hits, start=1)]
            return Answer(
                question=question,
                answer=list_answer(context),
                support=Support.direct,
                limitations=None,
                citations=citations,
                retrieved=context.hits,
                took_ms=elapsed(),
                mode="portfolio",
            )
    return answer
