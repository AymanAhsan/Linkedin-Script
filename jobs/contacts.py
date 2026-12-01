"""Who works where, and who to contact for a job.

Employer evidence, strongest first: a user-confirmed fact, the current role in
the person's LinkedIn headline, and finally the old search target stored in
`prospects.company`. Only the user can mark a fact verified.
"""

import re
from urllib.parse import urlencode

from .models import company_key
from .store import now_iso, transaction

REL_RANK = {"messaged": 3, "connected": 2, "pending": 1, "never": 0}

_SEGMENT_SPLIT = re.compile(r"\s*(?:\|\||\||•|·|—|–)\s*")
_EMPLOYER = re.compile(r"(?:@|\bat\b)\s*(?P<name>[^|,()]+)", re.IGNORECASE)
_NOT_CURRENT = re.compile(r"\b(former|formerly|previously|incoming|ex)\b|\bex-", re.IGNORECASE)
_SCHOOL = re.compile(r"\b(university|college|school|institute|academy)\b", re.IGNORECASE)
_RECRUITER = re.compile(r"recruit|talent|sourcer|people partner|human resources", re.IGNORECASE)
_ENGINEER = re.compile(r"engineer|\bswe\b|developer|\bsde\b|programmer", re.IGNORECASE)

_FAMILY_WORDS = {
    "backend": ("backend", "back-end", "server", "api", "services"),
    "platform": ("platform", "infrastructure", "sre", "cloud", "devops", "reliability"),
    "developer_tools": ("developer", "tooling", "devex", "tools"),
    "product": ("product", "full stack", "full-stack", "frontend", "web"),
    "applied_ai": ("ai", "llm", "applied", "agent"),
    "ml": ("machine learning", "ml"),
    "security": ("security",),
    "general": ("software engineer", "swe"),
}
_SEARCH_TITLE = {
    "backend": "backend engineer",
    "platform": "platform engineer",
    "developer_tools": "developer tools engineer",
    "product": "product engineer",
    "applied_ai": "ai engineer",
    "ml": "machine learning engineer",
    "security": "security engineer",
    "general": "software engineer",
}


def headline_employers(headline: str | None) -> list[str]:
    """Current employers named in a headline ('@ X' or 'at X'); never past roles or schools."""
    found = []
    for segment in _SEGMENT_SPLIT.split(headline or ""):
        if _NOT_CURRENT.search(segment):
            continue
        match = _EMPLOYER.search(segment)
        if not match:
            continue
        name = match["name"].strip().rstrip(".").strip()
        # Judge the employer named, not the whole segment: 'University Recruiter
        # @ Acme' works at Acme, 'Student at Example University' does not.
        if _SCHOOL.search(name):
            continue
        if len(name) >= 2 and name not in found:
            found.append(name)
    return found


def _kind(headline: str) -> str | None:
    if _RECRUITER.search(headline):
        return "recruiter"
    if _ENGINEER.search(headline):
        return "engineer"
    return None


def matches_referral_search(person: dict, job, settings: dict) -> bool:
    """Require a non-first-degree engineering result with current-employer evidence."""
    if not person.get("name") or person.get("degree") not in ("2nd", "3rd", "3rd+"):
        return False
    headline = person.get("headline", "")
    aliases = settings.get("company_aliases")
    return any(
        _kind(segment) == "engineer"
        and any(company_key(name, aliases) == job["company_key"]
                for name in headline_employers(segment))
        for segment in _SEGMENT_SPLIT.split(headline)
    )


def _upsert_fact(conn, prospect_id, ck, company, source, kind, ccny):
    row = conn.execute(
        "SELECT id, source FROM contact_facts WHERE prospect_id = ? AND company_key = ?",
        (prospect_id, ck),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO contact_facts (prospect_id, company_key, company, source, kind, ccny) "
            "VALUES (?,?,?,?,?,?)",
            (prospect_id, ck, company, source, kind, ccny),
        )
        return
    if row["source"] == "user":
        return  # the user's word is never overwritten
    if row["source"] == "search" and source == "headline":
        conn.execute(
            "UPDATE contact_facts SET source = 'headline', company = ? WHERE id = ?",
            (company, row["id"]),
        )
    conn.execute(
        "UPDATE contact_facts SET kind = COALESCE(kind, ?), ccny = MAX(ccny, ?) WHERE id = ?",
        (kind, ccny, row["id"]),
    )


def refresh_facts(conn, settings) -> None:
    """Derive employer facts from headlines and the old search company. Idempotent."""
    aliases = settings.get("company_aliases")
    ccny_names = [n.casefold() for n in settings.get("College_names", [])]
    rows = conn.execute("SELECT id, company, title FROM prospects").fetchall()
    with transaction(conn):
        for row in rows:
            headline = row["title"] or ""
            kind = _kind(headline)
            ccny = int(any(name in headline.casefold() for name in ccny_names))
            for name in headline_employers(headline):
                ck = company_key(name, aliases)
                if ck:
                    _upsert_fact(conn, row["id"], ck, name, "headline", kind, ccny)
            searched = (row["company"] or "").strip()
            ck = company_key(searched, aliases)
            if ck:
                _upsert_fact(conn, row["id"], ck, searched, "search", kind, ccny)


def add_contact(conn, name, profile_url, company, settings, *, title=None, kind=None,
                connected=False, verified=False, ccny=False, mutual=None, team=None) -> int:
    """Record a person the user vouches for. Returns the prospect id.

    A new person is inserted as status 'manual' owned by the job workflow. An
    existing prospect keeps its row (only a blank connected_at is filled when the
    user says they are connected); the claim happens when a thread is opened.
    """
    ck = company_key(company, settings.get("company_aliases"))
    if not ck:
        raise ValueError("a contact needs a company")
    stamp = now_iso()
    with transaction(conn):
        row = conn.execute(
            "SELECT id FROM prospects WHERE profile_url = ?", (profile_url,)
        ).fetchone()
        if row is None:
            prospect_id = conn.execute(
                "INSERT INTO prospects (name, profile_url, company, title, status, "
                "connected_at, outreach_owner) VALUES (?,?,?,?,'manual',?,'jobs')",
                (name, profile_url, None, title, stamp if connected else None),
            ).lastrowid
        else:
            prospect_id = row["id"]
            if connected:
                conn.execute(
                    "UPDATE prospects SET connected_at = COALESCE(connected_at, ?) WHERE id = ?",
                    (stamp, prospect_id),
                )
        conn.execute(
            "INSERT INTO contact_facts (prospect_id, company_key, company, source, verified, "
            "kind, ccny, mutual, team) VALUES (?,?,?,'user',?,?,?,?,?) "
            "ON CONFLICT (prospect_id, company_key) DO UPDATE SET company = excluded.company, "
            "source = 'user', verified = excluded.verified, kind = COALESCE(excluded.kind, kind), "
            "ccny = excluded.ccny, mutual = COALESCE(excluded.mutual, mutual), "
            "team = COALESCE(excluded.team, team)",
            (prospect_id, ck, company, int(verified), kind, int(ccny), mutual, team),
        )
    return prospect_id


_CONTACT_SQL = """
SELECT cf.source, cf.verified, cf.kind, cf.ccny, cf.mutual, cf.team,
       p.id AS prospect_id, p.name, p.profile_url, p.title AS headline, p.status,
       p.connection_sent_at, p.connected_at, p.messaged_at,
       o.id AS outreach_id, o.closed_at,
       EXISTS (SELECT 1 FROM job_events e WHERE e.outreach_id = o.id
               AND e.event IN ('message_sent', 'replied', 'referral_submitted')) AS ev_messaged
FROM contact_facts cf
JOIN prospects p ON p.id = cf.prospect_id
LEFT JOIN outreach o ON o.prospect_id = cf.prospect_id AND o.company_key = cf.company_key
WHERE cf.company_key = ?
"""


def _relationship(row) -> str:
    if row["messaged_at"] or row["ev_messaged"] or row["status"] in ("messaged", "replied"):
        return "messaged"
    if row["connected_at"] or row["status"] == "connected":
        return "connected"
    if row["connection_sent_at"] or row["status"] == "connection_sent":
        return "pending"
    return "never"


def _strength(row) -> int:
    if row["source"] == "user":
        return 3 if row["verified"] else 2
    return 2 if row["source"] == "headline" else 1


def _relevant(row, role_family) -> int:
    text = f"{row['headline'] or ''} {row['team'] or ''}".casefold()
    words = _FAMILY_WORDS.get(role_family or "general", ())
    return int(any(word in text for word in words))


def company_contacts(conn, ck: str, include_closed: bool = False) -> list[dict]:
    """Everyone with employer evidence at this company, with their relationship."""
    people = []
    for row in conn.execute(_CONTACT_SQL, (ck,)).fetchall():
        closed = row["closed_at"] is not None
        if closed and not include_closed:
            continue
        people.append({
            "prospect_id": row["prospect_id"], "name": row["name"],
            "profile_url": row["profile_url"], "headline": row["headline"] or "",
            "outreach_id": row["outreach_id"], "closed": closed,
            "relationship": _relationship(row), "verified": bool(row["verified"]),
            "source": row["source"], "kind": row["kind"], "ccny": bool(row["ccny"]),
            "mutual": row["mutual"], "team": row["team"], "_row": row,
        })
    return people


def _reason(person: dict) -> str:
    bits = ["verified employer" if person["verified"] else f"employer from {person['source']}"]
    bits.append(person["relationship"] if person["relationship"] != "never" else "not contacted yet")
    if person["ccny"]:
        bits.append("CCNY")
    if person["mutual"]:
        bits.append(f"mutual: {person['mutual']}")
    return ", ".join(bits)


def rank_contacts(conn, job_row, settings) -> dict:
    """{"primary", "backup", "recruiter"}, a role absent when nobody fits."""
    family = job_row["role_family"]
    people = [
        p for p in company_contacts(conn, job_row["company_key"])
        # Can't be invited, so only worth suggesting once a relationship exists.
        if p["_row"]["status"] != "email_required" or p["relationship"] != "never"
    ]
    engineers = [p for p in people if p["kind"] != "recruiter"]
    recruiters = [p for p in people if p["kind"] == "recruiter"]

    def engineer_key(p):
        return (
            p["verified"], _strength(p["_row"]), REL_RANK[p["relationship"]],
            int(p["ccny"] or bool(p["mutual"])), _relevant(p["_row"], family),
            -p["prospect_id"],
        )

    early = job_row["level"] in ("internship", "new_grad")
    early_re = re.compile(
        r"university|campus|early[\s-]?career|early talent|new grad|intern|emerging talent",
        re.IGNORECASE,
    )

    def recruiter_key(p):
        text = f"{p['headline']} {p['team'] or ''}"
        focus = bool(early_re.search(text)) if early else _relevant(p["_row"], family)
        return (int(focus), p["verified"], _strength(p["_row"]),
                REL_RANK[p["relationship"]], -p["prospect_id"])

    engineers.sort(key=engineer_key, reverse=True)
    recruiters.sort(key=recruiter_key, reverse=True)
    result = {}
    for role, person in (
        ("primary", engineers[0] if engineers else None),
        ("backup", engineers[1] if len(engineers) > 1 else None),
        ("recruiter", recruiters[0] if recruiters else None),
    ):
        if person:
            person = {k: v for k, v in person.items() if k != "_row"}
            person["reason"] = _reason(person)
            result[role] = person
    return result


def search_links(company: str, role_family: str | None, settings,
                 *, employees_only: bool = False) -> list[tuple[str, str]]:
    """LinkedIn people-search URLs for finding someone to ask. The user opens them."""
    def url(keywords: str) -> str:
        return "https://www.linkedin.com/search/results/people/?" + urlencode({"keywords": keywords})

    title = _SEARCH_TITLE.get(role_family or "general", "software engineer")
    ccny = (settings.get("College_names") or ["CCNY"])[0]
    links = [(f"{title.title()}s at {company}", url(f'"{company}" {title}'))]
    if title != "software engineer":
        links.append((f"Software engineers at {company}", url(f'"{company}" software engineer')))
    if employees_only:
        return links
    links.append((f"{ccny} alumni at {company}", url(f'"{company}" {ccny}')))
    links.append((f"Recruiters at {company}", url(f'"{company}" university recruiter')))
    return links
