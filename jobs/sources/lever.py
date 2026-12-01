"""Lever public Postings API source.

GET https://api.lever.co/v0/postings/{site}?mode=json  (EU sites: api.eu.lever.co)
Requirements usually live in `lists[]`, so those are included in the description.
"""

import re
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from ..models import JobPosting
from .base import parse_deadline
from .greenhouse import SourceError, get_json, html_to_text


def _workplace(value) -> str:
    key = re.sub(r"[^a-z]", "", str(value or "").casefold())
    return {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite"}.get(key, "")


def _created(ms) -> str | None:
    try:
        stamp = datetime.fromtimestamp(int(ms) / 1000, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return stamp.isoformat(timespec="seconds")


def _posting(item: dict, company: str) -> JobPosting:
    chunks = [item.get("descriptionPlain") or html_to_text(item.get("description"))]
    for block in item.get("lists") or []:
        heading = str(block.get("text") or "").strip()
        body = html_to_text(block.get("content"))
        chunks.append("\n".join(part for part in (heading, body) if part))
    chunks.append(item.get("additionalPlain") or html_to_text(item.get("additional")))
    description = "\n\n".join(c.strip() for c in chunks if c and c.strip())
    categories = item.get("categories") or {}
    return JobPosting(
        source="lever",
        company=company,
        title=str(item["text"]).strip(),
        url=item["hostedUrl"],
        external_id=str(item["id"]),
        location=(categories.get("location") or "").strip(),
        description=description,
        posted_at=_created(item.get("createdAt")),
        deadline=parse_deadline(description),
        employment_type=(categories.get("commitment") or "").strip(),
        workplace_type=_workplace(item.get("workplaceType")),
    )


class LeverSource:
    def __init__(self, company: str, site: str, opener=None, eu: bool = False):
        self.company = company
        self.site = site
        self.opener = opener
        self.eu = eu
        self.name = f"lever:{site}"

    def fetch(self) -> list[JobPosting]:
        host = "api.eu.lever.co" if self.eu else "api.lever.co"
        data = get_json(
            f"https://{host}/v0/postings/{quote(self.site, safe='')}?mode=json", self.opener
        )
        if not isinstance(data, list):
            raise SourceError("unexpected response shape")
        postings = []
        for item in data:
            try:
                postings.append(_posting(item, self.company))
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        return postings


def parse_url(url: str) -> tuple[str, str, bool] | None:
    """(site, posting id, is_eu) from a jobs.lever.co posting URL, else None."""
    parts = urlsplit((url or "").strip())
    host = parts.netloc.casefold()
    if host not in ("jobs.lever.co", "jobs.eu.lever.co"):
        return None
    match = re.match(r"^/([^/]+)/([0-9a-f]{8}-[0-9a-f-]{27})", parts.path, re.IGNORECASE)
    return (match[1], match[2], host == "jobs.eu.lever.co") if match else None


def fetch_one(url: str, opener=None, company: str | None = None) -> JobPosting:
    """The single posting behind a jobs.lever.co URL."""
    ref = parse_url(url)
    if not ref:
        raise ValueError("not a Lever posting URL")
    site, job_id, eu = ref
    host = "api.eu.lever.co" if eu else "api.lever.co"
    item = get_json(f"https://{host}/v0/postings/{quote(site, safe='')}/{job_id}", opener)
    if not isinstance(item, dict):
        raise SourceError("unexpected response shape")
    try:
        return _posting(item, company or site)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SourceError("malformed posting") from None
