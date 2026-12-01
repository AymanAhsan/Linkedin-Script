"""Draft text. States only facts from settings, the job, the contact record and
the chosen résumé bullet; nothing is invented."""

from datetime import datetime


def _first_name(contact: dict) -> str:
    name = (contact.get("name") or "").strip()
    return name.split()[0] if name else "there"


def _graduation(settings: dict) -> str:
    try:
        return datetime.strptime(settings["graduation"], "%Y-%m").strftime("%B %Y")
    except (KeyError, ValueError):
        return settings.get("graduation", "")


def _warmth(contact: dict, settings: dict) -> str:
    parts = []
    if contact.get("ccny"):
        parts.append(f"I noticed you also went to {settings.get('school_short', 'CCNY')}.")
    if contact.get("mutual"):
        parts.append(f"We share a mutual connection, {contact['mutual']}.")
    return " ".join(parts)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:") + "."


def compose(kind: str, *, job_title: str, company: str, contact: dict, settings: dict,
            project_sentence: str | None = None) -> str:
    """Draft body for one kind. Always names the exact job title and company."""
    first = _first_name(contact)
    sender = settings.get("sender_name", "")
    school = settings.get("school_short", "")
    grad = _graduation(settings)
    warmth = _warmth(contact, settings)
    team = contact.get("team")

    if kind == "connection_note":
        limit = settings.get("connection_note_limit", 300)
        base = f"Hi {first}, I'm {sender}, a {school} student interested in the {job_title} role at {company}."
        tail = " I'd love to connect."
        for extra in (warmth, ""):
            note = " ".join(part for part in (base, extra) if part) + tail
            if len(note) <= limit:
                return note
        short = f"Hi {first}, I'm interested in the {job_title} role at {company}. I'd love to connect."
        return _truncate(short, limit)

    if kind == "referral_request":
        lines = [f"Hi {first},", ""]
        intro = f"I'm {sender}, a {school} student graduating in {grad}. {warmth}".strip()
        body = f"{intro} I saw {company} is hiring for {job_title}."
        if team:
            body += f" I'd especially like to learn more about the {team} team."
        if project_sentence:
            body += f" {project_sentence}"
        lines += [body, "",
                  "Would you be open to referring me, or pointing me to the right person? "
                  "Happy to send my resume.", "", "Thanks,", sender]
        return "\n".join(lines)

    if kind == "recruiter_message":
        intro = f"I'm {sender}, a {school} student graduating in {grad}. {warmth}".strip()
        body = f"{intro} I'm interested in the {job_title} role at {company}."
        if project_sentence:
            body += f" {project_sentence}"
        return "\n".join([
            f"Hi {first},", "", body, "",
            "Could you point me to next steps, or the right person to talk to?",
            "", "Thanks,", sender,
        ])

    if kind == "follow_up":
        return "\n".join([
            f"Hi {first},", "",
            f"Following up on my earlier note about the {job_title} role at {company}. "
            "I'm still very interested, and no worries at all if the timing doesn't work.",
            "", "Thanks,", sender,
        ])

    raise ValueError(f"unknown draft kind: {kind}")
