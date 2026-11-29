"""Whole-portfolio context for questions that compare or list projects.

Search returns the few chunks most similar to a question, which works for
specific questions ("Have I used Kafka?") but not for questions that need every
project at once ("What is my most complex project?", "List all my AI work",
"... other than X"). For those, the model gets one compact line per project.
"""

import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.db import models as db
from app.services.experience import COMPLEXITY_RANK, INVOLVEMENT_RANK, project_stats
from app.services.retrieval import SearchHit
from app.services.tags import Tags, resolve_tags, tagged_project_ids

# Phrases that signal a question about the portfolio as a whole.
_PORTFOLIO_PATTERNS = [
    r"\b(most|least)\s+(complex|challenging|difficult|impactful|important|technical)",
    r"\b(biggest|largest|hardest|toughest|strongest|best|main|key|major)\b",
    r"\btop\s+\d+\b",
    r"\b(all|every|each)\b(\s+[\w-]+){0,3}\s+(projects?|work)\b",
    r"\b(complex|challenging|difficult)\s+(projects|work)\b",
    r"\blist\b",
    r"\bwhich\s+(of\s+my\s+)?projects?\b",
    r"\bhow\s+many\s+projects?\b",
    r"\b(other\s+than|apart\s+from|besides|except|excluding)\b",
    r"\b(summari[sz]e|overview\s+of)\s+(my\s+)?(experience|work|career|projects?|portfolio)\b",
    r"\bcompare\b",
]
_PORTFOLIO_RE = re.compile("|".join(_PORTFOLIO_PATTERNS), re.IGNORECASE)

SHOWN_SKILLS = 5
SUMMARY_CHARS = 110


def _short(text: str) -> str:
    """First sentence, capped, to keep one line per project compact."""
    first = re.split(r"(?<=[.!?])\s", text.strip(), maxsplit=1)[0]
    return (
        first if len(first) <= SUMMARY_CHARS else first[: SUMMARY_CHARS - 1].rsplit(" ", 1)[0] + "…"
    )


_COMPLEXITY_WORDS = re.compile(
    r"\b(complex|complexity|challenging|difficult|hard|hardest|toughest|tricky)\b", re.IGNORECASE
)
_EXCLUSION = re.compile(
    r"\b(?:other\s+than|apart\s+from|besides|except(?:\s+for)?|excluding)\s+(?:the\s+|my\s+)?"
    r"(.+?)(?:\s+(?:project|work|one))?\s*(?:[?.,;]|$)",
    re.IGNORECASE,
)
_STOP = {"the", "a", "an", "my", "of", "and", "project", "projects", "work", "one"}
# Words in category names too generic to identify a topic.
_GENERIC_CATEGORY_WORDS = {"engineering", "development", "design", "and", "quality", "productivity"}


def _tokens(text: str) -> set[str]:
    """Lower-case word tokens with a naive plural strip (llms -> llm)."""
    words = re.findall(r"[a-z0-9.+#/-]+", text.lower())
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words}


def topic_filter(
    projects: list[db.Project], matches: dict[str, list[str]]
) -> tuple[list[db.Project], list[str]]:
    """Projects tagged with a skill or category the question refers to (see `tags.py`)."""
    kept = [p for p in projects if p.id in matches]
    labels = sorted({label for p in kept for label in matches[p.id]})
    return kept, labels


MIN_COMPLEX_PROJECTS = 3


def excluded_terms(question: str) -> list[set[str]]:
    """Word sets for projects the question excludes ("other than daily digest")."""
    return [
        {w for w in re.findall(r"[a-z0-9]+", m.group(1).lower()) if w not in _STOP}
        for m in _EXCLUSION.finditer(question)
    ]


def _matches(project_name: str, words: set[str]) -> bool:
    name = set(re.findall(r"[a-z0-9]+", project_name.lower()))
    return bool(words) and words <= name


@dataclass
class Selection:
    projects: list[db.Project]
    note: str = ""
    topic_labels: list[str] = field(default_factory=list)
    by_complexity: bool = False
    excluded: list[str] = field(default_factory=list)


def select_projects(
    projects: list[db.Project], question: str, matches: dict[str, list[str]] | None = None
) -> Selection:
    """Narrow the list with simple logic so the model only has to explain, not filter."""
    notes = []
    removed: list[str] = []
    labels: list[str] = []
    by_complexity = False
    excluded = excluded_terms(question)
    if excluded:
        kept = [p for p in projects if not any(_matches(p.name, words) for words in excluded)]
        removed = [p.name for p in projects if p not in kept]
        if removed:
            notes.append(f"Excluded as requested: {', '.join(removed)}.")
        projects = kept
    topical, labels = topic_filter(projects, matches or {})
    if topical:
        notes.append(f"Showing projects tagged with: {', '.join(labels)}.")
        projects = topical
    if _COMPLEXITY_WORDS.search(question):
        by_complexity = True
        high = [p for p in projects if p.complexity == "high"]
        if len(high) < MIN_COMPLEX_PROJECTS:
            high += [p for p in projects if p.complexity == "medium"]
        notes.append(
            f"Showing only the {len(high)} most complex of {len(projects)} projects "
            "(rated by the difficulty of the problem solved)."
        )
        projects = high
    return Selection(projects, " ".join(notes), labels if topical else [], by_complexity, removed)


_LIST_QUESTION = re.compile(r"\b(all|list|which|every|what\s+are)\b", re.IGNORECASE)


def is_portfolio_question(question: str) -> bool:
    return bool(_PORTFOLIO_RE.search(question))


_SUPERLATIVE = re.compile(
    r"\b(most|least|biggest|largest|hardest|toughest|strongest|best|main|key|major|top\s+\d+)\b",
    re.IGNORECASE,
)


_BROAD = re.compile(
    r"\bwhat\b.*\b(have\s+i|i've|did\s+i)\b.*\b(built|done|worked\s+on|made|created|shipped|"
    r"delivered|implemented|developed)\b"
    r"|\b(my|all\s+my)\s+[\w/&+. -]{1,40}?\s+(work|experience|projects?)\b"
    r"|\bexperience\s+(with|in)\b",
    re.IGNORECASE,
)


def is_broad_question(question: str) -> bool:
    """A question about a whole area ("What AI features have I built?", "my Terraform work")."""
    return bool(_BROAD.search(question))


def is_list_question(question: str) -> bool:
    """Asks for a set of projects ("which", "all", "list"), not a judgement ("most ...")."""
    return bool(_LIST_QUESTION.search(question)) and not _SUPERLATIVE.search(question)


def _month(value) -> str:
    return value.strftime("%b %Y") if value else "?"


@dataclass
class PortfolioContext:
    hits: list[SearchHit]  # overview chunk per project, so citations link to projects
    listing: str  # text given to the model
    selection: Selection
    why: dict[str, str]  # project id -> short reason it is listed


def build_portfolio(session: Session, question: str = "") -> tuple[list[SearchHit], str]:
    context = portfolio_context(session, question)
    return context.hits, context.listing


def portfolio_context(
    session: Session, question: str = "", tags: Tags | None = None
) -> PortfolioContext:
    """One labelled line per project ([P1], [P2], ...), most complex first."""
    projects = list(
        session.scalars(
            select(db.Project).options(
                selectinload(db.Project.skill_links).selectinload(db.ProjectSkill.skill),
                selectinload(db.Project.category_links).selectinload(db.ProjectCategory.category),
            )
        )
    )
    projects.sort(key=lambda p: (COMPLEXITY_RANK.get(p.complexity, 9), p.name))
    if tags is None and question:
        tags = resolve_tags(session, question)
    matches = tagged_project_ids(session, tags) if tags else {}
    selection = select_projects(projects, question, matches)
    projects, note = selection.projects, selection.note
    why: dict[str, str] = {}
    stats = project_stats(session, projects)
    overviews = {
        c.project_id: c
        for c in session.scalars(
            select(db.Chunk).where(db.Chunk.chunk_type == db.ChunkType.overview.value)
        )
    }

    hits: list[SearchHit] = []
    lines: list[str] = []
    for project in projects:
        overview = overviews.get(project.id)
        if overview is None:
            continue
        hits.append(SearchHit(chunk=overview, project_name=project.name, score=0.0))
        s = stats[project.id]
        skills = sorted(project.skill_links, key=lambda link: INVOLVEMENT_RANK[link.involvement])[
            :SHOWN_SKILLS
        ]
        work = (
            f"{s.pr_count} PRs, {_month(s.started_on)}–{_month(s.last_activity_on)}"
            if s.pr_count
            else "personal project"
        )
        reason = f": {project.complexity_reason}" if project.complexity_reason else ""
        hands_on = {"implemented", "collaborated"}
        skill_text = ", ".join(
            link.skill.name
            if link.involvement in hands_on
            else f"{link.skill.name} ({link.involvement})"
            for link in skills
        )
        confidence = "" if project.confidence == "high" else f" | {project.confidence} confidence"
        why[project.id] = (
            project.complexity_reason
            if selection.by_complexity and project.complexity_reason
            else _short(project.summary)
        )
        lines.append(
            f"[P{len(hits)}] {project.name} ({work}{confidence})\n"
            f"  complexity {project.complexity}{reason}\n"
            f"  skills: {skill_text}\n"
            f"  summary: {_short(project.summary)}"
        )
    header = f"{note}\n\n" if note else ""
    return PortfolioContext(hits, header + "\n".join(lines), selection, why)


def list_answer(context: PortfolioContext) -> str:
    """A complete, formatted list for "which / all / list" questions — no model needed."""
    sel = context.selection
    n = len(context.hits)
    if sel.topic_labels and sel.by_complexity:
        intro = f"Your most complex projects tagged {', '.join(sel.topic_labels)} ({n}):"
    elif sel.topic_labels:
        intro = f"Your projects tagged {', '.join(sel.topic_labels)} ({n}):"
    elif sel.by_complexity:
        intro = f"Your {n} most complex projects, rated by the difficulty of the problem solved:"
    else:
        intro = f"All {n} of your projects, most complex first:"
    if sel.excluded:
        intro += f" (excluding {', '.join(sel.excluded)})"
    lines = [
        f"- {hit.project_name} [{i}]: {context.why[hit.chunk.project_id]}"
        for i, hit in enumerate(context.hits, start=1)
    ]
    return intro + "\n" + "\n".join(lines)
