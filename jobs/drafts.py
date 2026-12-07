"""Draft text. States only facts from settings, the job, the contact record and
the chosen résumé bullet; nothing is invented.

Wording lives in TEMPLATES (str.format strings). `settings["templates"]` may
override any key. Placeholders left empty (no sender, no school, no graduation,
no project...) simply vanish: runs of spaces are collapsed per line and the
text is stripped, so a missing optional value never leaves a gap.

Placeholders: {first} {sender} {school} {grad} {company} {job_title} {team}
{project} {warmth} {who} {who_interested} {intro} {team_sentence}
"""

import re
from datetime import datetime
from string import Formatter

from .settings import school_label

TEMPLATES = {
    "shared_school": "I noticed you also went to {school}.",
    "shared_mutual": "We share a mutual connection, {mutual}.",
    "connection_note": (
        "Hi {first}, {who_interested} the {job_title} role at {company}."
        "{warmth_lead} I'd love to connect."
    ),
    "connection_note_short": (
        "Hi {first}, I'm interested in the {job_title} role at {company}. I'd love to connect."
    ),
    "referral_request": (
        "Hi {first},\n\n"
        "{intro} I saw {company} is hiring for {job_title}. {team_sentence} {project}\n\n"
        "Would you be open to referring me, or pointing me to the right person? "
        "Happy to send my resume.\n\n"
        "Thanks,\n{sender}"
    ),
    "recruiter_message": (
        "Hi {first},\n\n"
        "{intro} I'm interested in the {job_title} role at {company}. {project}\n\n"
        "Could you point me to next steps, or the right person to talk to?\n\n"
        "Thanks,\n{sender}"
    ),
    "follow_up": (
        "Hi {first},\n\n"
        "Following up on my earlier note about the {job_title} role at {company}. "
        "I'm still very interested, and no worries at all if the timing doesn't work.\n\n"
        "Thanks,\n{sender}"
    ),
}

DRAFT_KINDS = ("connection_note", "referral_request", "recruiter_message", "follow_up")

PLACEHOLDERS = frozenset({
    "first", "sender", "school", "grad", "company", "job_title", "team", "project",
    "warmth", "warmth_lead", "who", "who_interested", "intro", "team_sentence", "mutual",
})


def _first_name(contact: dict) -> str:
    name = (contact.get("name") or "").strip()
    return name.split()[0] if name else "there"


def _graduation(settings: dict) -> str:
    value = settings.get("graduation")
    if not value:
        return ""
    try:
        return datetime.strptime(value, "%Y-%m").strftime("%B %Y")
    except (TypeError, ValueError):
        return str(value)


def _template(settings: dict, key: str) -> str:
    overrides = settings.get("templates") or {}
    unknown = sorted(set(overrides) - set(TEMPLATES))
    if unknown:
        raise ValueError(
            f"unknown template key {unknown[0]!r} in settings['templates']; "
            f"known keys: {', '.join(sorted(TEMPLATES))}"
        )
    return overrides.get(key) or TEMPLATES[key]


def _render(key: str, template: str, values: dict) -> str:
    """str.format with a ValueError naming the template for any bad placeholder,
    then whitespace tidied so empty optional parts leave no gap."""
    try:
        fields = [name for _, name, _, _ in Formatter().parse(template) if name is not None]
    except ValueError as exc:
        raise ValueError(f"template {key!r} is malformed: {exc}") from None
    for name in fields:
        root = re.split(r"[.\[]", name, maxsplit=1)[0]
        if root not in PLACEHOLDERS:
            shown = root or "(positional)"
            raise ValueError(
                f"template {key!r} uses unknown placeholder {{{shown}}}; "
                f"allowed: {', '.join(sorted(PLACEHOLDERS))}"
            )
    try:
        text = template.format(**values)
    except (KeyError, IndexError, ValueError, AttributeError) as exc:
        raise ValueError(f"template {key!r} could not be filled: {exc}") from None
    lines = [re.sub(r" {2,}", " ", line).strip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def _warmth(contact: dict, settings: dict) -> str:
    parts = []
    school = school_label(settings)
    if contact.get("ccny") and school:
        parts.append(_render("shared_school", _template(settings, "shared_school"),
                             {"school": school}))
    if contact.get("mutual"):
        parts.append(_render("shared_mutual", _template(settings, "shared_mutual"),
                             {"mutual": contact["mutual"]}))
    return " ".join(parts)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:") + "."


def _who(sender: str, school: str) -> str:
    """"I'm Sam, a State U student", dropping whichever half is not configured."""
    head = f"I'm {sender}" if sender else "I'm"
    clause = f"a {school} student" if school else ""
    if sender and clause:
        return f"{head}, {clause}"
    return f"{head} {clause}".strip()


def compose(kind: str, *, job_title: str, company: str, contact: dict, settings: dict,
            project_sentence: str | None = None) -> str:
    """Draft body for one kind. Always names the exact job title and company."""
    if kind not in DRAFT_KINDS:
        raise ValueError(f"unknown draft kind: {kind}")

    sender = (settings.get("sender_name") or "").strip()
    school = school_label(settings)
    grad = _graduation(settings)
    warmth = _warmth(contact, settings)
    who = _who(sender, school)
    if sender and not school:
        who_interested = f"I'm {sender}, interested in"
    else:
        who_interested = f"{who} interested in"
    if grad:
        joiner = ", " if (sender and not school) else " "
        identity = f"{who}{joiner}graduating in {grad}." if (sender or school)             else f"I'm graduating in {grad}."
    else:
        identity = f"{who}." if (sender or school) else ""
    team = contact.get("team") or ""
    values = {
        "first": _first_name(contact), "sender": sender, "school": school, "grad": grad,
        "company": company, "job_title": job_title, "team": team,
        "project": project_sentence or "", "warmth": warmth, "who": who,
        "who_interested": who_interested,
        "intro": f"{identity} {warmth}".strip(),
        "team_sentence": (f"I'd especially like to learn more about the {team} team."
                          if team else ""),
        "mutual": contact.get("mutual") or "",
        "warmth_lead": "",
    }

    if kind == "connection_note":
        limit = settings.get("connection_note_limit", 300)
        template = _template(settings, "connection_note")
        for extra in (warmth, ""):
            values["warmth_lead"] = f" {extra}" if extra else ""
            note = _render("connection_note", template, values)
            if len(note) <= limit:
                return note
        short = _render("connection_note_short", _template(settings, "connection_note_short"),
                        values)
        return _truncate(short, limit)

    return _render(kind, _template(settings, kind), values)
