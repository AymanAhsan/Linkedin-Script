"""Source protocol and shared posting helpers."""

import re
from datetime import date
from typing import Protocol

from ..models import JobPosting

_LINKEDIN_JOB_URL = re.compile(
    r"https?://(?:[a-z0-9-]+\.)?linkedin\.com/(?:comm/)?jobs/view/(?:[^/?#\s]*?-)?(\d{6,})",
    re.IGNORECASE,
)


def linkedin_job_id(text: str) -> str | None:
    match = _LINKEDIN_JOB_URL.search(text or "")
    return match[1] if match else None


_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_DEADLINE_RE = re.compile(
    r"(?:apply\s+by|applications?\s+(?:close|closes|due|deadline)|application\s+deadline|"
    r"deadline|closes?(?:\s+on)?|due(?:\s+by)?)"
    r"\s*(?:is|:|on|by|-)?\s*"
    r"(?P<month>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
    r"(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<year>20\d\d)",
    re.IGNORECASE,
)


def parse_deadline(text: str | None) -> str | None:
    """ISO date from an 'apply by / deadline: Month D, YYYY' statement, else None.

    A statement without a year is not guessed at.
    """
    if not text:
        return None
    match = _DEADLINE_RE.search(text)
    if not match:
        return None
    try:
        found = date(
            int(match["year"]), _MONTHS[match["month"][:3].lower()], int(match["day"])
        )
    except ValueError:
        return None
    return found.isoformat()


class Source(Protocol):
    name: str  # unique, e.g. "greenhouse:acme"

    def fetch(self) -> list[JobPosting]:
        """Return current postings; raise on failure."""
        ...
