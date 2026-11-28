"""Work out what a prep session should cover, and how well the engineer's experience covers it.

- role:    the model lists the areas an interviewer would cover for the role and level;
- jd:      the model extracts only the requirements the job description states;
- project: fixed interview angles for a deep-dive, no model needed.

Coverage is decided by code from the data, never by the model, in this order:
1. a known skill (or alias): the strongest recorded involvement;
2. a common interview term mapped in `vocabulary.py` ("distributed systems", "message queues");
3. an engineering category: how many projects belong to it;
4. a named technology that is not a known skill: it must literally appear in the work;
5. any other concept: similarity of the closest evidence (hybrid search).
"""

import json
import logging
import re
from dataclasses import asdict, dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.db import models as db
from app.llm import ChatMessage, LLMProvider
from app.services.experience import INVOLVEMENT_RANK
from app.services.retrieval import SearchMode, search
from app.services.vocabulary import normalise, targets_for

logger = logging.getLogger(__name__)

MAX_TOPICS = 12
MAX_JD_REQUIREMENTS = 20
EVIDENCE_PROJECTS = 3

# Similarity thresholds for concepts (nomic-embed-text, cosine), measured on real data:
# topics the engineer clearly has scored 0.665-0.77; topics they clearly lack scored up to
# 0.64. Between 0.62 and 0.66 the two overlap, so "partial" is only a weak signal there.
STRONG_SIMILARITY = 0.66
PARTIAL_SIMILARITY = 0.62
CATEGORY_STRONG_PROJECTS = 2

HANDS_ON = {"implemented", "collaborated"}
INDIRECT = {"modified", "used"}


@dataclass
class Topic:
    name: str
    type: str = "concept"  # "technology" | "concept"
    importance: str = "required"  # "required" | "nice_to_have" (JD); always required otherwise
    why: str = ""
    coverage: str = db.Coverage.none.value
    reason: str = ""
    evidence_projects: list[str] = field(default_factory=list)


# ---------- Topics from the model ----------

ROLE_PROMPT = """\
You are a senior technical interviewer. List the technical areas you would cover when \
interviewing a candidate for the role below. Return 8-12 areas, most important first. Use \
short canonical names ("PostgreSQL", "System design", "REST API design", "Concurrency"). \
Include every focus area the user gives. Do not assume anything about the candidate."""

JD_PROMPT = """\
Extract the technical requirements stated in the job description below. Only include \
technologies and concepts the text actually mentions; never add your own. Use short \
canonical names ("PostgreSQL", not "Postgres DB"). Put must-haves in "required" and \
anything marked preferred, bonus, plus or nice to have in "nice_to_have". Split lists into \
separate items ("Kafka or RabbitMQ" -> "Kafka", "RabbitMQ")."""

_TOPIC_ITEM = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "type": {"type": "string", "enum": ["technology", "concept"]},
        "why": {"type": "string"},
    },
    "required": ["name", "type", "why"],
}
ROLE_SCHEMA = {
    "type": "object",
    "properties": {"topics": {"type": "array", "items": _TOPIC_ITEM}},
    "required": ["topics"],
}
_REQUIREMENT_LIST = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "type": {"type": "string", "enum": ["technology", "concept"]},
        },
        "required": ["name", "type"],
    },
}
JD_SCHEMA = {
    "type": "object",
    "properties": {
        "role": {"type": "string"},
        "experience_level": {"type": ["string", "null"]},
        "required": _REQUIREMENT_LIST,
        "nice_to_have": _REQUIREMENT_LIST,
    },
    "required": ["role", "experience_level", "required", "nice_to_have"],
}


def _chat_json(llm: LLMProvider, system: str, user: str, schema: dict) -> dict:
    messages = [ChatMessage("system", system), ChatMessage("user", user)]
    last_error: Exception | None = None
    for _ in range(2):
        reply = llm.chat(messages, json_schema=schema)
        try:
            match = re.search(r"\{.*\}", reply, re.DOTALL)
            return json.loads(match.group(0) if match else reply)
        except (json.JSONDecodeError, AttributeError) as exc:
            last_error = exc
    raise ValueError(f"model did not return valid JSON: {last_error}")


def _dedupe(topics: list[Topic], limit: int = MAX_TOPICS) -> list[Topic]:
    seen: set[str] = set()
    unique = []
    for t in topics:
        key = t.name.strip().casefold()
        if t.name.strip() and key not in seen:
            seen.add(key)
            t.name = t.name.strip()
            unique.append(t)
    return unique[:limit]


def role_topics(
    llm: LLMProvider, role: str, experience_level: str | None, focus_areas: list[str]
) -> list[Topic]:
    request = f"Role: {role}"
    if experience_level:
        request += f"\nExperience: {experience_level}"
    if focus_areas:
        request += f"\nFocus areas: {', '.join(focus_areas)}"
    data = _chat_json(llm, ROLE_PROMPT, request, ROLE_SCHEMA)
    topics = [
        Topic(name=str(t.get("name", "")), type=t.get("type", "concept"), why=t.get("why", ""))
        for t in data.get("topics", [])
        if isinstance(t, dict)
    ]
    # Focus areas are always covered, even if the model forgot one.
    named = {t.name.casefold() for t in topics}
    topics = [
        Topic(name=a, why="Requested focus area") for a in focus_areas if a.casefold() not in named
    ] + topics
    return _dedupe(topics)


def jd_requirements(llm: LLMProvider, jd_text: str) -> tuple[list[Topic], dict]:
    data = _chat_json(llm, JD_PROMPT, f"Job description:\n\n{jd_text}", JD_SCHEMA)
    topics = [
        Topic(name=str(r.get("name", "")), type=r.get("type", "concept"), importance=importance)
        for importance in ("required", "nice_to_have")
        for r in data.get(importance, [])
        if isinstance(r, dict)
    ]
    role = {"role": data.get("role") or None, "experience_level": data.get("experience_level")}
    return _dedupe(topics, MAX_JD_REQUIREMENTS), role


PROJECT_ANGLES = [
    ("Architecture", "architecture"),
    ("Key decisions and trade-offs", "decisions"),
    ("Challenges and failures", "challenges"),
    ("Data and database design", "data"),
    ("Scaling and performance", "performance"),
    ("Reliability and error handling", "reliability"),
    ("Testing and rollout", "testing"),
    ("Outcomes and lessons learned", "outcomes"),
]


def project_topics(project: db.Project) -> list[Topic]:
    """Deep-dive angles; coverage reflects how much the project's record says about each."""
    text = " ".join(
        [
            project.implementation or "",
            project.architecture or "",
            " ".join(project.my_contributions),
        ]
    ).lower()
    has = {
        "architecture": bool(project.architecture) or len(project.implementation or "") > 200,
        "decisions": bool(project.decisions),
        "challenges": bool(project.challenges),
        "data": any(
            w in text for w in ("schema", "database", "mongo", "postgres", "migration", "index")
        ),
        "performance": bool(project.metrics)
        or any(w in text for w in ("performance", "latency", "faster", "concurren")),
        "reliability": any(
            w in text for w in ("retry", "timeout", "failure", "dlq", "dead-letter", "idempot")
        ),
        "testing": any(w in text for w in ("test", "rollout", "feature flag", "canary")),
        "outcomes": bool(project.metrics),
    }
    return [
        Topic(
            name=name,
            coverage=db.Coverage.strong.value if has[key] else db.Coverage.partial.value,
            reason="Covered in the project record"
            if has[key]
            else "Little detail recorded; be ready to explain from memory",
            evidence_projects=[project.id],
        )
        for name, key in PROJECT_ANGLES
    ]


# ---------- Coverage ----------


def _skill_index(session: Session) -> dict[str, db.Skill]:
    index: dict[str, db.Skill] = {}
    for skill in session.scalars(select(db.Skill)):
        index[skill.name.casefold()] = skill
        for alias in skill.aliases:
            index.setdefault(alias.casefold(), skill)
    return index


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9.+#/-]+", text.lower()))


def _vocabulary_projects(session: Session, phrase: str) -> tuple[bool, list[str], str] | None:
    """(any hands-on skill, project ids, description) for mapped interview terms."""
    targets = targets_for(phrase)
    if not targets:
        return None
    hands_on = False  # a hands-on skill, or a category with several projects
    projects: list[str] = []
    names: list[str] = []
    for target in targets:
        kind, _, value = target.partition(":")
        if kind == "category":
            category = session.scalar(select(db.Category).where(db.Category.name == value))
            if category is None:
                continue
            ids = session.scalars(
                select(db.ProjectCategory.project_id).where(
                    db.ProjectCategory.category_id == category.id
                )
            ).all()
            if ids:
                names.append(value)
                projects += [i for i in ids if i not in projects]
            if len(ids) >= CATEGORY_STRONG_PROJECTS:
                hands_on = True
            continue
        condition = db.Skill.name == value if kind == "skill" else db.Skill.name.startswith(value)
        links = session.scalars(
            select(db.ProjectSkill)
            .join(db.Skill)
            .where(condition)
            .options(selectinload(db.ProjectSkill.skill))
        ).all()
        real = [link for link in links if link.involvement not in {"discussed", "mentioned"}]
        if real:
            names += [n for n in dict.fromkeys(link.skill.name for link in real) if n not in names]
            projects += [link.project_id for link in real if link.project_id not in projects]
            hands_on |= any(link.involvement in HANDS_ON for link in real)
    if not projects:
        return None
    return hands_on, projects, ", ".join(names[:4])


def _category_projects(session: Session, topic: Topic) -> tuple[db.Category, list[str]] | None:
    """A category whose name contains every word of the topic ("Observability")."""
    words = _words(normalise(topic.name)) - {"and", "&"}
    if not words:
        return None
    for category in session.scalars(select(db.Category)):
        if words <= _words(category.name):
            ids = session.scalars(
                select(db.ProjectCategory.project_id).where(
                    db.ProjectCategory.category_id == category.id
                )
            ).all()
            return category, list(ids)
    return None


def _term_projects(session: Session, term: str) -> list[str]:
    """Projects whose chunks literally mention the term (case-insensitive, whole word)."""
    pattern = rf"\m{re.escape(term.lower())}\M"
    rows = session.scalars(
        select(db.Chunk.project_id)
        .where(func.lower(db.Chunk.content).op("~")(pattern), db.Chunk.project_id.is_not(None))
        .distinct()
    ).all()
    return list(rows)


def assess_coverage(
    session: Session, llm: LLMProvider, topic: Topic, skills: dict[str, db.Skill]
) -> Topic:
    def decide(coverage: db.Coverage, reason: str, projects: list[str]) -> Topic:
        topic.coverage = coverage.value
        topic.reason = reason
        topic.evidence_projects = (
            [] if coverage == db.Coverage.none else projects[:EVIDENCE_PROJECTS]
        )
        return topic

    # 1. A known skill: involvement decides ("Python fundamentals" counts as "Python").
    skill = skills.get(topic.name.casefold()) or skills.get(normalise(topic.name))
    if skill is not None:
        links = session.scalars(
            select(db.ProjectSkill)
            .where(db.ProjectSkill.skill_id == skill.id)
            .options(selectinload(db.ProjectSkill.project))
        ).all()
        links = sorted(links, key=lambda link: INVOLVEMENT_RANK[link.involvement])
        if links:
            best = links[0].involvement
            real = [
                link.project.id
                for link in links
                if link.involvement not in {"discussed", "mentioned"}
            ]
            if best in HANDS_ON:
                hands_on = sum(link.involvement in HANDS_ON for link in links)
                return decide(db.Coverage.strong, f"Hands-on in {hands_on} project(s)", real)
            if best in INDIRECT:
                return decide(
                    db.Coverage.partial,
                    f"Worked with an existing {skill.name} setup ({best})",
                    real,
                )
            return decide(db.Coverage.none, f"Only {best}, not used hands-on", [])

    # 2. A common interview term mapped to skills/categories in the data.
    mapped = _vocabulary_projects(session, topic.name)
    if mapped is not None:
        hands_on, projects, via = mapped
        if hands_on:
            return decide(db.Coverage.strong, f"Via {via}", projects)
        if projects:
            return decide(db.Coverage.partial, f"Via {via}", projects)

    # 3. An engineering category.
    category = _category_projects(session, topic)
    if category is not None:
        cat, ids = category
        if len(ids) >= CATEGORY_STRONG_PROJECTS:
            return decide(db.Coverage.strong, f"{len(ids)} projects in {cat.name}", ids)
        if ids:
            return decide(db.Coverage.partial, f"1 project in {cat.name}", ids)

    # 4. A named technology that isn't a known skill must appear literally in the work.
    if topic.type == "technology":
        mentioned = _term_projects(session, topic.name)
        if not mentioned:
            return decide(db.Coverage.none, "No evidence found in your experience", [])
        return decide(db.Coverage.partial, f"Mentioned in {len(mentioned)} project(s)", mentioned)

    # 5. A concept: closest evidence by meaning.
    result = search(session, llm, topic.name, mode=SearchMode.hybrid, limit=8)
    best_similarity = max((h.vector_score or 0.0) for h in result.hits) if result.hits else 0.0
    projects = list(dict.fromkeys(h.chunk.project_id for h in result.hits if h.chunk.project_id))
    if best_similarity >= STRONG_SIMILARITY:
        return decide(db.Coverage.strong, "Closely matching evidence in your projects", projects)
    if best_similarity >= PARTIAL_SIMILARITY:
        return decide(db.Coverage.partial, "Related evidence, not a direct match", projects)
    return decide(db.Coverage.none, "No evidence found in your experience", [])


def analyse_session(session: Session, llm: LLMProvider, prep: db.PrepSession) -> list[Topic]:
    """Compute topics and coverage for a session and store them in `requirements`."""
    inputs = prep.inputs
    match prep.kind:
        case db.PrepKind.role:
            topics = role_topics(
                llm, inputs["role"], inputs.get("experience_level"), inputs.get("focus_areas", [])
            )
        case db.PrepKind.jd:
            topics, extracted = jd_requirements(llm, inputs["jd_text"])
            prep.inputs = {**inputs, "extracted": extracted}
        case db.PrepKind.project:
            project = session.get(db.Project, inputs["project_id"])
            topics = project_topics(project)
        case _:
            raise ValueError(f"unknown prep kind {prep.kind}")

    if prep.kind != db.PrepKind.project:
        skills = _skill_index(session)
        topics = [assess_coverage(session, llm, t, skills) for t in topics]

    prep.requirements = [asdict(t) for t in topics]
    session.commit()
    logger.info(
        "Prep session %s: %s topics (%s)",
        prep.id,
        len(topics),
        ", ".join(f"{t.name}={t.coverage}" for t in topics),
    )
    return topics
