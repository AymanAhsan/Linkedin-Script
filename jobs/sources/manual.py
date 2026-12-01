"""Manual source: a pasted URL plus details the user typed in."""

import re

from ..models import JobPosting
from .base import parse_deadline

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def build_posting(url: str, title: str, company: str, location: str = "",
                  description: str = "", deadline: str | None = None,
                  employment_type: str = "", workplace_type: str = "") -> JobPosting:
    """A JobPosting from user-supplied fields.

    `deadline` may be an ISO date or text such as "apply by: June 1, 2027"; when
    absent, a deadline stated in the description is used.
    """
    url, title, company = (url or "").strip(), (title or "").strip(), (company or "").strip()
    if not (url and title and company):
        raise ValueError("a manual posting needs a url, title and company")
    stated = None
    if deadline:
        deadline = deadline.strip()
        stated = deadline if _ISO_DATE.match(deadline) else parse_deadline(deadline)
    stated = stated or parse_deadline(description)
    return JobPosting(
        source="manual", company=company, title=title, url=url,
        location=location.strip(), description=description or "",
        deadline=stated, employment_type=employment_type,
        workplace_type=workplace_type,
    )


class ManualSource:
    """Adapter so manually entered postings can flow through the same path."""

    name = "manual"

    def __init__(self, postings: list[JobPosting] | None = None):
        self._postings = list(postings or [])

    def fetch(self) -> list[JobPosting]:
        return list(self._postings)
