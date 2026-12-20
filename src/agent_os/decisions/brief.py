"""The decision brief: how an agent asks the owner to decide.

Modelled on a staff brief: the bottom line comes first, then the situation, two to
five mutually exclusive options with their consequences, a recommendation and
why, the risk and how reversible the choice is, and a deadline with the default
the agent will assume if nobody answers.
"""

from __future__ import annotations

import json
import string
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

RISK_LEVELS = ("low", "medium", "high")
REVERSIBILITY = ("reversible", "costly", "irreversible")
OPTION_KEYS = tuple(string.ascii_uppercase[:5])
MAX_TEXT = 4000


class BriefError(ValueError):
    """The brief does not follow the format; the message lists every problem."""


@dataclass
class Option:
    key: str
    label: str
    consequences: str


@dataclass
class Brief:
    title: str
    bottom_line: str
    situation: str
    options: list[Option]
    recommendation: str
    recommendation_why: str
    risk_level: str
    reversibility: str
    risk_notes: str = ""
    deadline: str | None = None
    default_option: str | None = None
    work_item: str | None = None
    source: str = "agent"
    dedupe_key: str | None = None
    links: list[str] = field(default_factory=list)

    def option(self, key: str) -> Option | None:
        return next((o for o in self.options if o.key == key), None)

    @property
    def high_risk(self) -> bool:
        return self.risk_level == "high" or self.reversibility == "irreversible"

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    def to_markdown(self) -> str:
        lines = [f"# Decision: {self.title}", "", f"**Bottom line:** {self.bottom_line}", ""]
        if self.deadline:
            default = self.option(self.default_option or "")
            tail = f"; if no answer: {default.key}. {default.label}" if default else ""
            lines += [f"**Deadline:** {self.deadline}{tail}", ""]
        lines += ["## Situation", "", self.situation, "", "## Options", ""]
        for o in self.options:
            lines.append(f"- **{o.key}. {o.label}**: {o.consequences}")
        rec = self.option(self.recommendation)
        lines += [
            "",
            f"## Recommendation: {self.recommendation}. {rec.label if rec else ''}",
            "",
            self.recommendation_why,
            "",
            f"## Risk: {self.risk_level}, {self.reversibility}",
        ]
        if self.risk_notes:
            lines += ["", self.risk_notes]
        if self.links:
            lines += ["", "## Links", ""] + [f"- {u}" for u in self.links]
        return "\n".join(lines) + "\n"


def _text(data: dict[str, Any], key: str, errors: list[str], required: bool = True) -> str:
    value = data.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            errors.append(f"{key} is required")
        return ""
    if not isinstance(value, str):
        errors.append(f"{key} must be a string")
        return ""
    if len(value) > MAX_TEXT:
        errors.append(f"{key} is longer than {MAX_TEXT} characters")
    return value.strip()


def normalize_deadline(value: str, tz: str = "") -> str:
    """ISO 8601 in, UTC ISO out. A deadline without an offset is local time."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz)) if tz else dt.astimezone()
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def parse_brief(data: Any, tz: str = "") -> Brief:
    """Validate a brief from JSON; raises BriefError listing every problem."""
    if not isinstance(data, dict):
        raise BriefError("a brief must be a JSON object")
    errors: list[str] = []
    known = set(Brief.__dataclass_fields__)
    unknown = sorted(set(data) - known)
    if unknown:
        errors.append(f"unknown fields: {', '.join(unknown)}")

    title = _text(data, "title", errors)
    if len(title) > 120:
        errors.append("title must be 120 characters or fewer")
    bottom_line = _text(data, "bottom_line", errors)
    situation = _text(data, "situation", errors)

    options: list[Option] = []
    raw_options = data.get("options")
    if not isinstance(raw_options, list) or not 2 <= len(raw_options) <= 5:
        errors.append("options must be a list of 2 to 5 options")
        raw_options = raw_options if isinstance(raw_options, list) else []
    for i, raw in enumerate(raw_options[:5]):
        expected = OPTION_KEYS[i]
        if not isinstance(raw, dict):
            errors.append(f"option {expected} must be an object")
            continue
        key = raw.get("key")
        if key != expected:
            errors.append(f"option {i + 1} must have key {expected!r} (options are A, B, C ...)")
        label = raw.get("label")
        consequences = raw.get("consequences")
        if not isinstance(label, str) or not label.strip():
            errors.append(f"option {expected} needs a label")
            label = ""
        if not isinstance(consequences, str) or not consequences.strip():
            errors.append(f"option {expected} needs consequences")
            consequences = ""
        options.append(Option(expected, label.strip(), consequences.strip()))
    keys = {o.key for o in options}

    recommendation = data.get("recommendation")
    if not isinstance(recommendation, str) or recommendation not in keys:
        errors.append(f"recommendation must be one of the option keys {sorted(keys)}")
    recommendation_why = _text(data, "recommendation_why", errors)
    risk_level = data.get("risk_level")
    if not isinstance(risk_level, str) or risk_level not in RISK_LEVELS:
        errors.append(f"risk_level must be one of {RISK_LEVELS}")
    reversibility = data.get("reversibility")
    if not isinstance(reversibility, str) or reversibility not in REVERSIBILITY:
        errors.append(f"reversibility must be one of {REVERSIBILITY}")
    risk_notes = _text(data, "risk_notes", errors, required=False)

    deadline = data.get("deadline")
    if not isinstance(deadline, str) or not deadline.strip():
        errors.append("deadline is required: an ISO 8601 time (no offset = local time)")
        deadline = None
    else:
        try:
            deadline = normalize_deadline(deadline, tz)
        except (ValueError, KeyError):
            errors.append(f"deadline {deadline!r} is not an ISO 8601 time")
            deadline = None
    default_option = data.get("default_option")
    if not isinstance(default_option, str) or default_option not in keys:
        errors.append("default_option is required: the option key taken if nobody answers")

    links = data.get("links", [])
    if not isinstance(links, list) or not all(isinstance(u, str) for u in links):
        errors.append("links must be a list of strings")
        links = []
    for u in links:
        if urlsplit(u).scheme not in ("http", "https"):
            errors.append(f"link {u[:60]!r} must be an http(s) URL")
    optional: dict[str, str | None] = {}
    for key in ("work_item", "source", "dedupe_key"):
        value = data.get(key)
        if value is not None and not isinstance(value, str):
            errors.append(f"{key} must be a string")
            value = None
        value = value.strip() if isinstance(value, str) else None
        if key == "dedupe_key" and value == "":
            errors.append("dedupe_key must not be empty (leave it out instead)")
        optional[key] = value or None

    if errors:
        raise BriefError("; ".join(errors))
    return Brief(
        title=title,
        bottom_line=bottom_line,
        situation=situation,
        options=options,
        recommendation=str(recommendation),
        recommendation_why=recommendation_why,
        risk_level=str(risk_level),
        reversibility=str(reversibility),
        risk_notes=risk_notes,
        deadline=deadline,
        default_option=default_option,
        work_item=optional["work_item"],
        source=optional["source"] or "agent",
        dedupe_key=optional["dedupe_key"],
        links=list(links),
    )


def brief_from_row(row: Any) -> Brief:
    options = [Option(**o) for o in json.loads(row["options_json"])]
    return Brief(
        title=row["title"],
        bottom_line=row["bottom_line"],
        situation=row["situation"],
        options=options,
        recommendation=row["recommendation"],
        recommendation_why=row["recommendation_why"],
        risk_level=row["risk_level"],
        reversibility=row["reversibility"],
        risk_notes=row["risk_notes"] or "",
        deadline=row["deadline"],
        default_option=row["default_option"],
        work_item=row["work_item_ref"],
        source=row["source"],
        dedupe_key=row["dedupe_key"],
        links=json.loads(row["links_json"] or "[]"),
    )


def json_schema() -> dict[str, Any]:
    """JSON Schema for agents; ``parse_brief`` is the authority."""
    option = {
        "type": "object",
        "required": ["key", "label", "consequences"],
        "additionalProperties": False,
        "properties": {
            "key": {"type": "string", "enum": list(OPTION_KEYS)},
            "label": {"type": "string", "minLength": 1},
            "consequences": {"type": "string", "minLength": 1},
        },
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "agent-os decision brief",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "title",
            "bottom_line",
            "situation",
            "options",
            "recommendation",
            "recommendation_why",
            "risk_level",
            "reversibility",
            "deadline",
            "default_option",
        ],
        "properties": {
            "title": {"type": "string", "maxLength": 120},
            "bottom_line": {"type": "string", "description": "What you need decided, first."},
            "situation": {"type": "string"},
            "options": {"type": "array", "minItems": 2, "maxItems": 5, "items": option},
            "recommendation": {"type": "string", "enum": list(OPTION_KEYS)},
            "recommendation_why": {"type": "string"},
            "risk_level": {"type": "string", "enum": list(RISK_LEVELS)},
            "reversibility": {"type": "string", "enum": list(REVERSIBILITY)},
            "risk_notes": {"type": "string"},
            "deadline": {
                "type": "string",
                "description": "ISO 8601 time; without an offset it is local time",
            },
            "default_option": {"type": "string", "enum": list(OPTION_KEYS)},
            "work_item": {"type": "string", "description": "e.g. owner/repo#123"},
            "source": {"type": "string", "description": "who files it, e.g. agent name"},
            "dedupe_key": {
                "type": "string",
                "minLength": 1,
                "description": "same key = same brief, filed once",
            },
            "links": {"type": "array", "items": {"type": "string", "pattern": "^https?://"}},
        },
    }
