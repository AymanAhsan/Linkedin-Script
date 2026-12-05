"""Shared types for the job discovery and referral workflow.

The jobs package does not import browser_actions or Playwright. The CLI
provides browser-backed sources to the sync pipeline.
"""

import re
from dataclasses import dataclass, field

# Job-level lifecycle (jobs.status).
JOB_STATUSES = ("new", "review", "rejected", "applied", "interview", "dismissed")

# Contact-level and job-level events, append-only (job_events.event).
EVENTS = (
    "connection_requested",
    "accepted",
    "message_sent",
    "replied",
    "referral_submitted",
    "applied",
    "interview",
    "follow_up_sent",
    "dismissed",
)

DRAFT_KINDS = ("connection_note", "referral_request", "recruiter_message", "follow_up")
DRAFT_STATUSES = ("open", "sent", "cancelled")
CONTACT_ROLES = ("primary", "backup", "recruiter")
ELIGIBILITY = ("eligible", "unclear", "ineligible")


@dataclass
class JobPosting:
    """One posting as a source reported it. Sources produce these and nothing else."""

    source: str                      # "greenhouse" | "lever" | "linkedin" | "gmail" | "manual"
    company: str
    title: str
    url: str
    external_id: str | None = None   # the source's own posting id
    location: str = ""
    description: str = ""            # plain text; "" when the source has none
    requisition_id: str | None = None
    posted_at: str | None = None     # ISO date or datetime
    deadline: str | None = None      # ISO date, only when stated
    employment_type: str = ""        # source's own label, e.g. Lever "Intern"
    workplace_type: str = ""         # "remote" | "hybrid" | "onsite" | ""


@dataclass
class FilterResult:
    accepted: bool                   # False -> stored as status "rejected"
    eligibility: str                 # one of ELIGIBILITY
    role_family: str | None
    level: str | None                # "internship" | "new_grad" | None
    score: int                       # 0-100; >= config high_fit_score notifies
    reasons: list[str] = field(default_factory=list)


_COMPANY_SUFFIXES = re.compile(
    r"\b(inc|incorporated|llc|ltd|corp|corporation|co|company|plc|technologies|labs)\b\.?"
)


def company_key(name: str | None, aliases: dict | None = None) -> str:
    """Comparable form of an employer name. `aliases` maps alias -> canonical."""
    raw = (name or "").casefold().strip()
    if not raw:
        return ""

    def squash(value: str) -> str:
        stripped = _COMPANY_SUFFIXES.sub(" ", value.casefold())
        key = re.sub(r"[^a-z0-9]+", "", stripped)
        # A name made only of suffix words ("Labs") must not collapse to "".
        return key or re.sub(r"[^a-z0-9]+", "", value.casefold())

    key = squash(raw)
    for alias, canonical in (aliases or {}).items():
        if squash(alias) == key:
            return squash(canonical)
    return key


def normalize_text(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).strip()
