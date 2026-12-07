"""LinkedIn job-alert emails via the official Gmail API (read-only scope).

Email content is data only: no link from a message is ever followed. Tokens,
message bodies and subjects are never logged or put in error messages.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import time
import urllib.request
import webbrowser
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from ..models import JobPosting
from .base import linkedin_job_id
from .greenhouse import DEFAULT_TIMEOUT, USER_AGENT, SourceError, send

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
LOGIN_HINT = "run `python cli.py gmail-login`"


class GmailAuthError(SourceError):
    pass


# ---------------------------------------------------------------- parsing

_SEPARATOR = re.compile(r"^[\s\-_=*~–—]{5,}$")
_NOISE = re.compile(
    r"^(view job|apply( now| with resume)?|see all jobs|easy apply|actively (recruiting|hiring)|"
    r"be an early applicant|promoted|new|\d+ (applicants?|connections?|school alumni).*|"
    r"you are receiving.*|unsubscribe.*|this email was intended.*|help center.*|"
    r"learn why we included this.*|your job alert.*|jobs? (similar|recommended).*)$",
    re.IGNORECASE,
)


def _is_linkedin_sender(message) -> bool:
    sender = str(message.get("From", ""))
    match = re.search(r"@([a-z0-9.-]+)", sender, re.IGNORECASE)
    domain = match[1].casefold() if match else ""
    return domain == "linkedin.com" or domain.endswith(".linkedin.com")


def _clean(line: str) -> str:
    return re.sub(r"\s+", " ", line.replace("\xa0", " ")).strip()


def _posting(job_id: str, title: str, company: str, location: str) -> JobPosting | None:
    if not (title and company):
        return None
    return JobPosting(
        source="gmail",
        company=company,
        title=title,
        url=f"https://www.linkedin.com/jobs/view/{job_id}",
        external_id=job_id,
        location=location,
    )


def _split_company_location(lines: list[str]) -> tuple[str, str]:
    """Company and location from the lines after the title."""
    if len(lines) >= 2:
        return lines[0], lines[1]
    if lines and " · " in lines[0]:
        company, _, location = lines[0].partition(" · ")
        return company.strip(), location.strip()
    return (lines[0], "") if lines else ("", "")


def parse_text(text: str) -> list[JobPosting]:
    """Blocks of `title / company / location / View job: <link>`."""
    found: dict[str, JobPosting] = {}
    pending: list[str] = []
    for raw in (text or "").splitlines():
        line = _clean(raw)
        if not line:
            continue
        if _SEPARATOR.match(line):
            pending = []
            continue
        job_id = linkedin_job_id(line)
        if job_id:
            if job_id not in found and pending:
                tail = pending[-3:]
                title, rest = tail[0], tail[1:]
                if len(tail) == 2 and " · " not in tail[1]:
                    rest = [tail[1]]
                company, location = _split_company_location(rest)
                posting = _posting(job_id, title, company, location)
                if posting:
                    found[job_id] = posting
            pending = []
            continue
        if line.startswith(("http://", "https://")) or _NOISE.match(line):
            continue
        pending.append(line)
    return list(found.values())


class _AlertHtml(HTMLParser):
    """Collect (anchor | text) events in document order."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.events: list[tuple[str, str, str]] = []
        self._href_id: str | None = None
        self._anchor_text: list[str] = []
        self._in_anchor = False
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            self._in_anchor = True
            self._href_id = linkedin_job_id(href)
            self._anchor_text = []

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag == "a" and self._in_anchor:
            self._in_anchor = False
            text = _clean(" ".join(self._anchor_text))
            if self._href_id:
                self.events.append(("a", self._href_id, text))
            elif text:
                self.events.append(("t", "", text))
            self._href_id = None

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_anchor:
            self._anchor_text.append(data)
        elif _clean(data):
            self.events.append(("t", "", _clean(data)))


def parse_html(markup: str) -> list[JobPosting]:
    parser = _AlertHtml()
    parser.feed(markup or "")
    parser.close()
    found: dict[str, JobPosting] = {}
    current: str | None = None
    title = ""
    trailing: list[str] = []

    def finish():
        if current and current not in found:
            company, location = _split_company_location(trailing[:2])
            posting = _posting(current, title, company, location)
            if posting:
                found[current] = posting

    for kind, job_id, text in parser.events:
        if kind == "a":
            if not text or _NOISE.match(text):
                continue  # image-only or "View job" anchors never start a block
            if job_id != current:
                finish()
                current, title, trailing = job_id, text, []
            continue
        if current and not _NOISE.match(text) and len(trailing) < 2:
            trailing.append(text)
    finish()
    return list(found.values())


def parse_email_bytes(raw: bytes) -> list[JobPosting]:
    """Job postings in one RFC 822 message; [] for non-LinkedIn senders."""
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception:
        return []
    if not _is_linkedin_sender(message):
        return []
    postings: list[JobPosting] = []
    for kind, parse in (("plain", parse_text), ("html", parse_html)):
        try:
            part = message.get_body(preferencelist=(kind,))
            content = part.get_content() if part else ""
        except Exception:
            continue
        postings = parse(content)
        if postings:
            break
    return postings


# ----------------------------------------------------------------- sources

class EmlDirSource:
    """Read *.eml files from a directory (offline testing and manual export)."""

    def __init__(self, path):
        self.path = Path(path).expanduser()
        self.name = "eml"

    def fetch(self) -> list[JobPosting]:
        if not self.path.is_dir():
            raise SourceError("eml directory missing")
        found: dict[str, JobPosting] = {}
        for file in sorted(self.path.glob("*.eml")):
            try:
                postings = parse_email_bytes(file.read_bytes())
            except OSError:
                continue
            for posting in postings:
                found.setdefault(posting.external_id, posting)
        return list(found.values())


# -------------------------------------------------------------- OAuth/token

def _expand(path) -> Path:
    return Path(os.path.expanduser(str(path)))


def _load_client(credentials_file) -> dict:
    path = _expand(credentials_file)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise GmailAuthError(f"Gmail credentials file missing or unreadable; {LOGIN_HINT}") from None
    client = data.get("installed") or data.get("web") or data
    if not isinstance(client, dict) or not client.get("client_id"):
        raise GmailAuthError(f"Gmail credentials file is not an OAuth client file; {LOGIN_HINT}")
    return client


def _write_token(token_file, token: dict) -> None:
    """Atomic write, owner-only permissions (best effort on Windows)."""
    path = _expand(token_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(token, handle)
    os.replace(temp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _post_form(url, fields: dict, opener=None) -> dict:
    request = urllib.request.Request(
        url,
        data=urlencode(fields).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT},
        method="POST",
    )
    body = send(request, opener)
    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError:
        raise SourceError("bad JSON") from None
    if not isinstance(data, dict):
        raise SourceError("unexpected response shape")
    return data


def _token_record(response: dict, previous: dict | None, now: float) -> dict:
    token = dict(previous or {})
    token["access_token"] = response["access_token"]
    token["expires_at"] = now + int(response.get("expires_in", 3600))
    if response.get("refresh_token"):
        token["refresh_token"] = response["refresh_token"]
    token["scope"] = response.get("scope", token.get("scope", SCOPE))
    return token


class _Callback(BaseHTTPRequestHandler):
    def do_GET(self):
        query = parse_qs(urlsplit(self.path).query)
        self.server.result = {k: v[0] for k, v in query.items()}
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Signed in. You can close this tab and return to the terminal.")

    def log_message(self, *args):  # silence: URLs carry the auth code
        pass


def login(credentials_file, token_file, *, open_browser=None, opener=None,
          timeout: int = 300, clock=time.time) -> None:
    """Interactive OAuth installed-app flow (loopback redirect + PKCE).

    Opens the user's browser; waits for one redirect to 127.0.0.1.
    """
    client = _load_client(credentials_file)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
    state = secrets.token_urlsafe(24)
    server = HTTPServer(("127.0.0.1", 0), _Callback)
    server.result = None
    server.timeout = timeout
    redirect = f"http://127.0.0.1:{server.server_port}"
    url = client.get("auth_uri", AUTH_URI) + "?" + urlencode({
        "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code",
        "scope": SCOPE, "code_challenge": challenge.rstrip(b"=").decode("ascii"),
        "code_challenge_method": "S256", "state": state,
        "access_type": "offline", "prompt": "consent",
    })
    # Print the URL too, so a headless machine can still be signed in by opening it elsewhere.
    print("Open this URL to sign in to Gmail (it expects a browser on this machine):")
    print(url, flush=True)
    try:
        (open_browser or webbrowser.open)(url)
    except (OSError, webbrowser.Error):
        pass  # no usable browser here; the printed URL is the fallback
    try:
        deadline = clock() + timeout
        while server.result is None and clock() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    result = server.result or {}
    if result.get("state") != state or not result.get("code"):
        raise GmailAuthError("Gmail sign-in was not completed")
    fields = {
        "code": result["code"], "client_id": client["client_id"],
        "redirect_uri": redirect, "grant_type": "authorization_code",
        "code_verifier": verifier,
    }
    if client.get("client_secret"):
        fields["client_secret"] = client["client_secret"]
    response = _post_form(client.get("token_uri", TOKEN_URI), fields, opener)
    if "access_token" not in response or "refresh_token" not in response:
        raise GmailAuthError("Gmail sign-in returned no refresh token")
    _write_token(token_file, _token_record(response, None, clock()))


class GmailSource:
    name = "gmail"

    def __init__(self, settings: dict, opener=None, clock=time.time):
        self.label = settings.get("label", "job-alerts")
        self.credentials_file = settings.get("credentials_file")
        self.token_file = settings.get("token_file")
        self.max_messages = int(settings.get("max_messages", 50))
        self.opener = opener
        self.clock = clock
        self._token: dict | None = None

    # -- auth
    def _load_token(self) -> dict:
        if not self.credentials_file or not self.token_file:
            raise GmailAuthError(f"Gmail credentials/token not configured; {LOGIN_HINT}")
        if not _expand(self.credentials_file).is_file():
            raise GmailAuthError(f"Gmail credentials file not found; {LOGIN_HINT}")
        try:
            token = json.loads(_expand(self.token_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise GmailAuthError(f"Gmail token not found; {LOGIN_HINT}") from None
        if not isinstance(token, dict) or not token.get("refresh_token"):
            raise GmailAuthError(f"Gmail token invalid; {LOGIN_HINT}")
        return token

    def _refresh(self, token: dict) -> dict:
        client = _load_client(self.credentials_file)
        fields = {
            "client_id": client["client_id"], "grant_type": "refresh_token",
            "refresh_token": token["refresh_token"],
        }
        if client.get("client_secret"):
            fields["client_secret"] = client["client_secret"]
        try:
            response = _post_form(client.get("token_uri", TOKEN_URI), fields, self.opener)
        except SourceError as exc:
            if exc.status in (400, 401):  # revoked or expired grant
                raise GmailAuthError(f"Gmail authorization expired; {LOGIN_HINT}") from None
            raise
        if "access_token" not in response:
            raise GmailAuthError(f"Gmail token refresh failed; {LOGIN_HINT}")
        updated = _token_record(response, token, self.clock())
        _write_token(self.token_file, updated)
        return updated

    def _access_token(self, force_refresh: bool = False) -> str:
        if self._token is None:
            self._token = self._load_token()
        fresh = self._token.get("access_token") and self._token.get("expires_at", 0) - 60 > self.clock()
        if force_refresh or not fresh:
            self._token = self._refresh(self._token)
        return self._token["access_token"]

    # -- API
    def _api(self, path: str, params: dict | None = None) -> dict:
        url = f"{API}/{path}" + ("?" + urlencode(params, doseq=True) if params else "")
        for attempt in (0, 1):
            request = urllib.request.Request(url, headers={
                "Authorization": f"Bearer {self._access_token(force_refresh=attempt == 1)}",
                "Accept": "application/json", "User-Agent": USER_AGENT,
            })
            try:
                body = send(request, self.opener, DEFAULT_TIMEOUT)
            except SourceError as exc:
                if exc.status == 401 and attempt == 0:
                    continue
                raise
            try:
                data = json.loads(body.decode("utf-8"))
            except ValueError:
                raise SourceError("bad JSON") from None
            if not isinstance(data, dict):
                raise SourceError("unexpected response shape")
            return data
        raise SourceError("HTTP 401", 401)  # pragma: no cover

    def _label_id(self) -> str:
        labels = self._api("labels").get("labels") or []
        for entry in labels:
            if isinstance(entry, dict) and entry.get("name", "").casefold() == self.label.casefold():
                return entry["id"]
        raise SourceError("Gmail label not found")

    def _message_ids(self, label_id: str) -> list[str]:
        ids: list[str] = []
        page = None
        while len(ids) < self.max_messages:
            params = {"labelIds": label_id,
                      "maxResults": min(100, self.max_messages - len(ids))}
            if page:
                params["pageToken"] = page
            data = self._api("messages", params)
            ids += [m["id"] for m in data.get("messages") or [] if isinstance(m, dict) and "id" in m]
            page = data.get("nextPageToken")
            if not page:
                break
        return ids[: self.max_messages]

    def fetch(self) -> list[JobPosting]:
        label_id = self._label_id()
        found: dict[str, JobPosting] = {}
        for message_id in self._message_ids(label_id):
            data = self._api(f"messages/{quote(message_id, safe='')}", {"format": "raw"})
            try:
                raw = base64.urlsafe_b64decode(data["raw"] + "=" * (-len(data["raw"]) % 4))
            except (KeyError, TypeError, ValueError):
                continue
            for posting in parse_email_bytes(raw):
                found.setdefault(posting.external_id, posting)
        return list(found.values())
