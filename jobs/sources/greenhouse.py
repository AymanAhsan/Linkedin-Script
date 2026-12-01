"""Greenhouse public Job Board API source, plus the HTTP and HTML helpers the
other sources share.

GET https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true
`content` is HTML-entity-escaped HTML. Nothing here needs credentials.
"""

import html
import json
import re
import urllib.error
import urllib.request
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit

from ..models import JobPosting
from .base import parse_deadline

DEFAULT_TIMEOUT = 20
USER_AGENT = "job-referral-workflow/1.0"
MAX_BYTES = 40_000_000


class SourceError(RuntimeError):
    """A fetch failed. The message carries a status or error class only."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def send(request, opener=None, timeout=DEFAULT_TIMEOUT) -> bytes:
    """Perform a request through an injectable opener; return the body of a 200.

    An opener is any callable `opener(request, timeout=...)` returning an object
    with `.read()` and optionally `.status`. Errors carry no URL or body text.
    """
    opener = opener or urllib.request.urlopen
    try:
        response = opener(request, timeout=timeout)
        status = getattr(response, "status", 200)
        body = response.read(MAX_BYTES)
        close = getattr(response, "close", None)
        if close:
            close()
    except urllib.error.HTTPError as exc:
        raise SourceError(f"HTTP {exc.code}", exc.code) from None
    except SourceError:
        raise
    except Exception as exc:  # URLError, timeout, reset: class name only
        raise SourceError(type(exc).__name__) from None
    if status != 200:
        raise SourceError(f"HTTP {status}", status)
    return body


def get_json(url: str, opener=None, timeout=DEFAULT_TIMEOUT):
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}
    )
    body = send(request, opener, timeout)
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError:
        raise SourceError("bad JSON") from None


_BLOCK_TAGS = {"p", "div", "br", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol",
               "tr", "section", "article", "table"}


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS or tag == "li":
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(markup: str | None, escaped: bool = False) -> str:
    """Plain text from HTML. `escaped=True` first undoes one level of
    entity-escaping (Greenhouse `content`)."""
    if not markup:
        return ""
    if escaped:
        markup = html.unescape(markup)
    parser = _TextExtractor()
    parser.feed(markup)
    parser.close()
    text = "".join(parser.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _posting(item: dict, company: str) -> JobPosting:
    description = html_to_text(item.get("content"), escaped=True)
    location = item.get("location") or {}
    req = item.get("requisition_id")
    return JobPosting(
        source="greenhouse",
        company=item.get("company_name") or company,
        title=str(item["title"]).strip(),
        url=item["absolute_url"],
        external_id=str(item["id"]),
        location=(location.get("name") or "").strip() if isinstance(location, dict) else "",
        description=description,
        requisition_id=str(req) if req not in (None, "") else None,
        posted_at=item.get("first_published") or item.get("updated_at") or None,
        deadline=item.get("application_deadline") or parse_deadline(description),
    )


class GreenhouseSource:
    def __init__(self, company: str, board: str, opener=None):
        self.company = company
        self.board = board
        self.opener = opener
        self.name = f"greenhouse:{board}"

    def fetch(self) -> list[JobPosting]:
        url = (f"https://boards-api.greenhouse.io/v1/boards/"
               f"{quote(self.board, safe='')}/jobs?content=true")
        data = get_json(url, self.opener)
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(jobs, list):
            raise SourceError("unexpected response shape")
        postings = []
        for item in jobs:
            try:
                postings.append(_posting(item, self.company))
            except (KeyError, TypeError, ValueError, AttributeError):
                continue  # one malformed posting must not lose the rest
        return postings


_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io",
          "job-boards.eu.greenhouse.io", "boards.eu.greenhouse.io"}


def parse_url(url: str) -> tuple[str, str] | None:
    """(board, job id) from a Greenhouse-hosted posting URL, else None."""
    parts = urlsplit((url or "").strip())
    if parts.netloc.casefold() not in _HOSTS:
        return None
    match = re.match(r"^/([^/]+)/jobs/(\d+)", parts.path)
    return (match[1], match[2]) if match else None


def fetch_one(url: str, opener=None, company: str | None = None) -> JobPosting:
    """The single posting behind a boards/job-boards.greenhouse.io URL."""
    ref = parse_url(url)
    if not ref:
        raise ValueError("not a Greenhouse posting URL")
    board, job_id = ref
    item = get_json(
        f"https://boards-api.greenhouse.io/v1/boards/{quote(board, safe='')}/jobs/{job_id}",
        opener,
    )
    if not isinstance(item, dict):
        raise SourceError("unexpected response shape")
    try:
        return _posting(item, company or board)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SourceError("malformed posting") from None
