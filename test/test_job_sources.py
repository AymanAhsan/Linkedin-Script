"""Job source tests: offline, injected openers, synthetic fixtures only."""

import base64
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobs.sources import gmail, greenhouse, lever
from jobs.sources.greenhouse import SourceError
from jobs.store import canonical_url, job_keys

FIX = Path(__file__).parent / "fixtures" / "jobs"


class Resp:
    def __init__(self, body, status=200):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.status = status

    def read(self, limit=-1):
        return self.body

    def close(self):
        pass


def fixture(name) -> bytes:
    return (FIX / name).read_bytes()


def routing_opener(routes, seen=None):
    """routes: list of (substring, Resp | callable(request) -> Resp | Exception)."""
    def opener(request, timeout=None):
        assert timeout, "every request must set a timeout"
        if seen is not None:
            seen.append(request)
        for needle, answer in routes:
            if needle in request.full_url:
                answer = answer(request) if callable(answer) else answer
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(f"unexpected URL {request.full_url}")
    return opener


# ------------------------------------------------------------- greenhouse

def test_greenhouse_maps_fields_and_skips_malformed():
    seen = []
    opener = routing_opener([("boards-api.greenhouse.io", Resp(fixture("greenhouse_board.json")))], seen)
    source = greenhouse.GreenhouseSource("ExampleCorp", "examplecorp", opener)
    jobs = source.fetch()
    assert source.name == "greenhouse:examplecorp"
    assert seen[0].full_url.endswith("/v1/boards/examplecorp/jobs?content=true")
    assert [j.external_id for j in jobs] == ["1001", "1002"]
    first, second = jobs
    assert first.source == "greenhouse" and first.company == "ExampleCorp"
    assert first.location == "New York, NY" and first.requisition_id == "REQ-1001"
    assert first.posted_at == "2026-10-01T09:00:00-04:00"
    assert "<" not in first.description and "&lt;" not in first.description
    assert "Build services & tools." in first.description
    assert "- Python" in first.description and "- SQL" in first.description
    assert second.company == "ExampleCorp"          # fell back to the configured name
    assert second.posted_at == "2026-10-07T10:00:00-04:00"   # updated_at fallback
    assert second.deadline == "2026-12-31" and second.requisition_id is None


def test_greenhouse_deadline_parsed_from_text_when_field_missing():
    from jobs.sources.base import parse_deadline
    jobs = greenhouse.GreenhouseSource(
        "X", "x", routing_opener([("boards-api", Resp(fixture("greenhouse_board.json")))])
    ).fetch()
    assert jobs[0].deadline == parse_deadline("Application deadline: December 15, 2026")


@pytest.mark.parametrize("answer", [
    Resp(b"{}", 500),
    Resp(b"not json"),
    Resp([1, 2]),
    Resp({"nojobs": []}),
    urllib.error.HTTPError("https://x/secret-token", 404, "nf", {}, None),
    urllib.error.URLError("dns"),
])
def test_greenhouse_failures_raise_without_leaking_url(answer):
    source = greenhouse.GreenhouseSource("X", "x", routing_opener([("boards-api", answer)]))
    with pytest.raises(SourceError) as info:
        source.fetch()
    assert "secret-token" not in str(info.value) and "http" not in str(info.value).lower().replace("http ", "")


def test_greenhouse_fetch_one():
    seen = []
    opener = routing_opener([("/jobs/1001", Resp(fixture("greenhouse_single.json")))], seen)
    job = greenhouse.fetch_one("https://job-boards.greenhouse.io/examplecorp/jobs/1001?gh_src=z", opener)
    assert seen[0].full_url == "https://boards-api.greenhouse.io/v1/boards/examplecorp/jobs/1001"
    assert job.title.startswith("Software Engineer Intern") and job.description == "Single job body."
    assert job.external_id == "1001"
    with pytest.raises(ValueError):
        greenhouse.fetch_one("https://example.com/jobs/1", opener)


# ------------------------------------------------------------------ lever

def test_lever_maps_fields_and_includes_lists():
    seen = []
    opener = routing_opener([("api.lever.co", Resp(fixture("lever_postings.json")))], seen)
    jobs = lever.LeverSource("ExampleCorp", "examplecorp", opener).fetch()
    assert seen[0].full_url == "https://api.lever.co/v0/postings/examplecorp?mode=json"
    assert [j.external_id for j in jobs] == [
        "6ed76ce8-4156-4b60-b120-403538bd66cd", "11111111-2222-3333-4444-555555555555"]
    first, second = jobs
    assert first.company == "ExampleCorp" and first.employment_type == "Intern"
    assert first.workplace_type == "hybrid" and first.location == "New York, NY"
    assert "Requirements" in first.description
    assert "- Currently enrolled in a CS program" in first.description
    assert first.description.rstrip().endswith("Equal opportunity employer.")
    assert first.posted_at.startswith("2026-") and first.posted_at.endswith("+00:00")
    assert first.deadline == "2026-11-30"
    assert second.workplace_type == "onsite" and second.posted_at is None


@pytest.mark.parametrize("answer", [Resp(b"", 503), Resp(b"<html>"), Resp({"jobs": []})])
def test_lever_failures_raise(answer):
    with pytest.raises(SourceError):
        lever.LeverSource("X", "x", routing_opener([("lever.co", answer)])).fetch()


def test_lever_fetch_one_and_eu():
    seen = []
    opener = routing_opener([("lever.co", Resp(fixture("lever_single.json")))], seen)
    url = "https://jobs.lever.co/examplecorp/6ed76ce8-4156-4b60-b120-403538bd66cd/apply"
    job = lever.fetch_one(url, opener, company="ExampleCorp")
    assert seen[0].full_url == ("https://api.lever.co/v0/postings/examplecorp/"
                                "6ed76ce8-4156-4b60-b120-403538bd66cd")
    assert job.company == "ExampleCorp" and job.workplace_type == "remote"
    lever.fetch_one(url.replace("jobs.lever.co", "jobs.eu.lever.co"), opener)
    assert "api.eu.lever.co" in seen[1].full_url
    with pytest.raises(ValueError):
        lever.fetch_one("https://boards.greenhouse.io/x/jobs/1", opener)


# ------------------------------------------------------------ alert parsing

def test_text_alert_parses_blocks_and_dedupes():
    jobs = gmail.parse_email_bytes(fixture("alert_text.eml"))
    assert [(j.external_id, j.title, j.company, j.location) for j in jobs] == [
        ("4012345678", "Software Engineer Intern", "Acme Robotics", "New York, NY (Hybrid)"),
        ("4087654321", "New Grad Backend Engineer", "Globex Systems", "Remote"),
    ]
    assert all(j.source == "gmail" for j in jobs)
    assert jobs[0].url == "https://www.linkedin.com/jobs/view/4012345678"


def test_html_only_alert_parses_anchors():
    jobs = gmail.parse_email_bytes(fixture("alert_html_only.eml"))
    assert [(j.external_id, j.title, j.company, j.location) for j in jobs] == [
        ("4099999991", "Platform Engineer, New Grad", "Initech", "Austin, TX"),
        ("4099999992", "Security Engineer Intern", "Hooli", "Remote"),
    ]


def test_non_linkedin_sender_and_garbage_ignored():
    assert gmail.parse_email_bytes(fixture("non_linkedin.eml")) == []
    assert gmail.parse_email_bytes(b"\x00\xff not an email") == []


def test_tracking_links_canonicalise_to_one_key():
    jobs = gmail.parse_email_bytes(fixture("alert_text.eml"))
    tracked = "https://www.linkedin.com/comm/jobs/view/4012345678/?trackingId=AbC%3D%3D&refId=xyz"
    assert canonical_url(tracked) == jobs[0].url
    assert f"url:{jobs[0].url}" in job_keys(jobs[0])
    assert gmail.linkedin_job_id("https://www.linkedin.com/jobs/view/senior-swe-at-x-123456789/") == "123456789"
    assert gmail.linkedin_job_id("https://evil.example/jobs/view/123456789") is None


def test_eml_dir_source(tmp_path):
    for name in ("alert_text.eml", "alert_html_only.eml", "non_linkedin.eml"):
        (tmp_path / name).write_bytes(fixture(name))
    jobs = gmail.EmlDirSource(tmp_path).fetch()
    assert sorted(j.external_id for j in jobs) == [
        "4012345678", "4087654321", "4099999991", "4099999992"]
    with pytest.raises(SourceError):
        gmail.EmlDirSource(tmp_path / "missing").fetch()


# --------------------------------------------------------------- gmail API

def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.fixture
def files(tmp_path):
    cred = tmp_path / "client.json"
    cred.write_text(json.dumps({"installed": {
        "client_id": "cid", "client_secret": "csecret",
        "token_uri": "https://oauth2.googleapis.com/token"}}))
    token = tmp_path / "token.json"
    token.write_text(json.dumps({"access_token": "old", "refresh_token": "rt", "expires_at": 0}))
    return {"label": "job-alerts", "credentials_file": str(cred),
            "token_file": str(token), "max_messages": 10}


def gmail_routes(seen_auth, expire_first=False):
    state = {"expired": expire_first}

    def labels(request):
        seen_auth.append(request.get_header("Authorization"))
        if state["expired"]:
            state["expired"] = False
            return urllib.error.HTTPError(request.full_url, 401, "unauth", {}, None)
        return Resp({"labels": [{"id": "L1", "name": "INBOX"}, {"id": "L9", "name": "Job-Alerts"}]})

    def messages(request):
        qs = parse_qs(urlsplit(request.full_url).query)
        assert qs["labelIds"] == ["L9"]
        return Resp({"messages": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]})

    def message(request):
        name = {"m1": "alert_text.eml", "m2": "alert_html_only.eml", "m3": "non_linkedin.eml"}[
            urlsplit(request.full_url).path.rsplit("/", 1)[1]]
        assert "format=raw" in request.full_url
        return Resp({"raw": b64(fixture(name))})

    return [
        ("oauth2.googleapis.com/token", lambda r: Resp({"access_token": "new", "expires_in": 3600})),
        ("/users/me/labels", labels),
        ("/users/me/messages/", message),
        ("/users/me/messages?", messages),
    ]


def test_gmail_flow_refreshes_expired_token_and_persists_it(files):
    auth, seen = [], []
    source = gmail.GmailSource(files, routing_opener(gmail_routes(auth), seen), clock=lambda: 1000.0)
    jobs = source.fetch()
    assert sorted(j.external_id for j in jobs) == [
        "4012345678", "4087654321", "4099999991", "4099999992"]
    assert auth[0] == "Bearer new"                      # refreshed before the first call
    refresh = next(r for r in seen if "oauth2" in r.full_url)
    form = parse_qs(refresh.data.decode())
    assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == ["rt"]
    saved = json.loads(Path(files["token_file"]).read_text())
    assert saved["access_token"] == "new" and saved["refresh_token"] == "rt"
    assert saved["expires_at"] == 4600.0
    assert all(r.get_header("Authorization") is None for r in seen if "oauth2" in r.full_url)


def test_gmail_uses_valid_token_without_refresh_and_retries_once_on_401(files):
    Path(files["token_file"]).write_text(json.dumps(
        {"access_token": "live", "refresh_token": "rt", "expires_at": 10_000}))
    auth, seen = [], []
    opener = routing_opener(gmail_routes(auth, expire_first=True), seen)
    jobs = gmail.GmailSource(files, opener, clock=lambda: 1000.0).fetch()
    assert jobs
    assert auth == ["Bearer live", "Bearer new"]        # 401 -> refresh -> retry
    assert sum("oauth2" in r.full_url for r in seen) == 1


def test_gmail_missing_credentials_or_token_names_login_command(files, tmp_path):
    bad = dict(files, token_file=str(tmp_path / "nope.json"))
    with pytest.raises(gmail.GmailAuthError, match="python cli.py gmail-login"):
        gmail.GmailSource(bad, routing_opener([])).fetch()
    bad = dict(files, credentials_file=str(tmp_path / "nope.json"))
    with pytest.raises(gmail.GmailAuthError, match="python cli.py gmail-login"):
        gmail.GmailSource(bad, routing_opener([])).fetch()


def test_gmail_label_missing_and_server_error(files):
    routes = [("/labels", Resp({"labels": [{"id": "L1", "name": "INBOX"}]}))]
    Path(files["token_file"]).write_text(json.dumps(
        {"access_token": "live", "refresh_token": "rt", "expires_at": 10_000}))
    with pytest.raises(SourceError, match="label"):
        gmail.GmailSource(files, routing_opener(routes), clock=lambda: 1.0).fetch()
    with pytest.raises(SourceError, match="HTTP 500"):
        gmail.GmailSource(files, routing_opener([("/labels", Resp(b"{}", 500))]),
                          clock=lambda: 1.0).fetch()


def test_gmail_error_messages_never_contain_secrets(files):
    routes = [("oauth2", urllib.error.HTTPError("https://x", 400, "bad", {}, None))]
    with pytest.raises(gmail.GmailAuthError) as info:
        gmail.GmailSource(files, routing_opener(routes)).fetch()
    text = str(info.value)
    assert "rt" not in text.split() and "csecret" not in text and "gmail-login" in text


def test_gmail_scope_is_read_only():
    assert gmail.SCOPE == "https://www.googleapis.com/auth/gmail.readonly"


def test_login_flow_with_fake_browser_and_token_exchange(files, tmp_path):
    token_path = tmp_path / "fresh" / "token.json"
    captured = {}

    def fake_browser(url):
        query = parse_qs(urlsplit(url).query)
        captured["auth"] = query
        redirect = query["redirect_uri"][0]
        threading.Thread(
            target=lambda: urllib.request.urlopen(
                f"{redirect}?code=abc&state={query['state'][0]}", timeout=10).read(),
            daemon=True,
        ).start()

    def exchange(request):
        captured["form"] = parse_qs(request.data.decode())
        return Resp({"access_token": "a", "refresh_token": "r", "expires_in": 100})

    gmail.login(files["credentials_file"], token_path, open_browser=fake_browser,
                opener=routing_opener([("oauth2.googleapis.com/token", exchange)]),
                timeout=20, clock=lambda: 50.0)
    auth, form = captured["auth"], captured["form"]
    assert auth["scope"] == [gmail.SCOPE] and auth["code_challenge_method"] == ["S256"]
    assert auth["redirect_uri"][0].startswith("http://127.0.0.1:")
    import hashlib
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(form["code_verifier"][0].encode()).digest()).rstrip(b"=").decode()
    assert auth["code_challenge"] == [expected]
    assert form["code"] == ["abc"] and form["grant_type"] == ["authorization_code"]
    saved = json.loads(token_path.read_text())
    assert saved["refresh_token"] == "r" and saved["expires_at"] == 150.0


def test_login_rejects_wrong_state(files, tmp_path):
    def fake_browser(url):
        redirect = parse_qs(urlsplit(url).query)["redirect_uri"][0]
        threading.Thread(target=lambda: urllib.request.urlopen(
            f"{redirect}?code=abc&state=forged", timeout=10).read(), daemon=True).start()

    with pytest.raises(gmail.GmailAuthError):
        gmail.login(files["credentials_file"], tmp_path / "t.json",
                    open_browser=fake_browser, opener=routing_opener([]), timeout=20)
    assert not (tmp_path / "t.json").exists()
