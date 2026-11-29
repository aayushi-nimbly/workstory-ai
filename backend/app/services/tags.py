"""Find which of the engineer's skills and categories a question refers to.

Used by search (an extra ranked list of chunks tagged with those skills/categories) and
by portfolio routing (list the projects tagged with them). Combines:
- interview vocabulary ("infrastructure as code" -> Terraform), see `vocabulary.py`;
- direct skill names and aliases (short names like "Go" or "AI" must match case-exactly,
  so the verb "go" does not count);
- category names ("AI & GenAI" via "AI", "Database Design & Migration" via "database").
"""

import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import models as db
from app.services.vocabulary import normalise, targets_for

SHORT_NAME = 3  # names this short must match with exact capitalisation
_GENERIC_CATEGORY_WORDS = {
    "engineering",
    "development",
    "design",
    "and",
    "&",
    "quality",
    "productivity",
}


@dataclass
class Tags:
    skills: set[str] = field(default_factory=set)
    categories: set[str] = field(default_factory=set)
    # Categories matched only by a generic word in the question ("API", "backend"), not by a
    # named skill or vocabulary term. Too weak to imply experience on their own.
    generic_categories: set[str] = field(default_factory=set)

    def specific(self) -> "Tags":
        """Only named skills and vocabulary matches."""
        return Tags(set(self.skills), self.categories - self.generic_categories)

    def __bool__(self) -> bool:
        return bool(self.skills or self.categories)

    def labels(self) -> list[str]:
        return sorted(self.categories) + sorted(self.skills)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9.+#/-]+", text.lower()))


def _mentions(question: str, name: str) -> bool:
    if len(name) <= SHORT_NAME:
        return re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", question) is not None
    return re.search(rf"(?<![\w.]){re.escape(name.lower())}(?![\w])", question.lower()) is not None


def resolve_tags(session: Session, question: str) -> Tags:
    tags = Tags()
    skills = list(session.scalars(select(db.Skill)))
    categories = list(session.scalars(select(db.Category)))

    for target in targets_for(question):
        kind, _, value = target.partition(":")
        if kind == "skill":
            tags.skills.add(value)
        elif kind == "skill-prefix":
            tags.skills.update(s.name for s in skills if s.name.startswith(value))
        elif kind == "category":
            tags.categories.add(value)

    for skill in skills:
        if any(_mentions(question, n) for n in [skill.name, *skill.aliases]):
            tags.skills.add(skill.name)

    asked = _words(normalise(question))
    for category in categories:
        words = _words(category.name) - _GENERIC_CATEGORY_WORDS
        if words and words <= asked and category.name not in tags.categories:
            tags.categories.add(category.name)
            tags.generic_categories.add(category.name)

    known_skills = {s.name for s in skills}
    known_categories = {c.name for c in categories}
    tags.skills &= known_skills
    tags.categories &= known_categories
    tags.generic_categories &= tags.categories
    return tags


def tagged_project_ids(session: Session, tags: Tags) -> dict[str, list[str]]:
    """Project id -> matching tag labels. Skills only count when used, not just discussed."""
    matches: dict[str, list[str]] = {}
    if tags.skills:
        rows = session.execute(
            select(db.ProjectSkill.project_id, db.Skill.name)
            .join(db.Skill)
            .where(
                db.Skill.name.in_(tags.skills),
                db.ProjectSkill.involvement.not_in(["discussed", "mentioned"]),
            )
        ).all()
        for project_id, name in rows:
            matches.setdefault(project_id, []).append(name)
    if tags.categories:
        rows = session.execute(
            select(db.ProjectCategory.project_id, db.Category.name)
            .join(db.Category)
            .where(db.Category.name.in_(tags.categories))
        ).all()
        for project_id, name in rows:
            matches.setdefault(project_id, []).append(name)
    return matches
