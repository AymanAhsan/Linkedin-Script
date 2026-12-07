"""Posting -> FilterResult. Pure: no database, no network.

Hard rejects are explicit; anything uncertain is "unclear" and goes to review
instead of being dropped. Every decision appends a human-readable reason.
"""

import re
from datetime import datetime

from .models import FilterResult, JobPosting
from .settings import is_wildcard

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_SEASONS = {"spring": (1, 6), "summer": (5, 8), "fall": (8, 12), "autumn": (8, 12),
            "winter": (12, 12)}
_DATE_RE = re.compile(
    r"(?:\b(spring|summer|fall|autumn|winter|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*)"
    r"\.?\s+(?:of\s+)?)?\b(20\d\d)\b",
    re.IGNORECASE,
)

_SENIORITY = re.compile(r"\b(senior|sr|staff|principal|lead|manager)\b", re.IGNORECASE)
_ROMAN = re.compile(r"\b(II|III|IV)\b")  # case-sensitive on purpose

_ENGINEERING = re.compile(
    r"engineer|developer|\bswe\b|\bsde\b|programmer|software|technologist", re.IGNORECASE
)
_NOT_ENGINEERING = re.compile(
    r"\b(sales|solutions?|support|customer|field|hardware|mechanical|electrical|civil|"
    r"manufacturing|network)\s+(engineer|developer)|"
    r"\b(account executive|recruiter|marketing|designer|accountant|counsel)\b",
    re.IGNORECASE,
)

# Ordered: the first family whose pattern matches the title wins.
_FAMILIES = [
    ("security", r"security|appsec|cyber"),
    ("ml", r"machine learning|\bml\b|deep learning|computer vision|\bnlp\b"),
    ("applied_ai", r"applied ai|\bai\b|\bllm\b|generative|\bgenai\b|artificial intelligence"),
    ("developer_tools", r"developer tool|devtools|developer experience|\bdevex\b|"
                        r"developer productivity|tooling|build systems|\bsdk\b"),
    ("platform", r"platform|infrastructure|\bsre\b|reliability|devops|cloud|"
                 r"distributed systems"),
    ("backend", r"back[\s-]?end|\bapi\b|\bservers?\b"),
    ("product", r"product engineer|full[\s-]?stack|front[\s-]?end|\bweb\b|mobile"),
]
_FAMILY_RES = [(name, re.compile(pattern, re.IGNORECASE)) for name, pattern in _FAMILIES]

_INTERN = re.compile(r"\bintern(?:ship)?s?\b|\bco-?op\b", re.IGNORECASE)
_NEW_GRAD = re.compile(
    r"new[\s-]?grad|university grad|recent grad|early[\s-]?career|entry[\s-]?level|"
    r"graduate (?:program|engineer|software)|college grad|\bcampus\b",
    re.IGNORECASE,
)

_SOFTENERS = re.compile(
    r"preferred|\bplus\b|nice to have|bonus|ideally|a plus|desired", re.IGNORECASE
)
_YEARS = re.compile(r"(\d+)\s*(?:\+\s*)?(?:(?:-|–|to)\s*\d+\s*)?years?", re.IGNORECASE)
_ADVANCED_DEGREE = re.compile(r"ph\.?\s?d|master'?s|\bm\.?s\.? degree", re.IGNORECASE)


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text or "") if s.strip()]


def _parse_grad(value: str | None) -> tuple[int, int] | None:
    """(year, month) from "YYYY-MM"; None when no graduation date is configured."""
    if not value:
        return None
    year, month = value.split("-")
    return int(year), int(month)


def _family(title: str, description: str) -> str:
    for name, pattern in _FAMILY_RES:
        if pattern.search(title):
            return name
    # Generic title: let the description decide, but only on real evidence.
    best, best_hits = "general", 1
    for name, pattern in _FAMILY_RES:
        hits = len(pattern.findall((description or "")[:4000]))
        if hits > best_hits:
            best, best_hits = name, hits
    return best


def _level(job: JobPosting) -> str | None:
    head = f"{job.title} {job.employment_type}"
    if _INTERN.search(head):
        return "internship"
    if _NEW_GRAD.search(head):
        return "new_grad"
    desc = job.description or ""
    intern, grad = _INTERN.search(desc), _NEW_GRAD.search(desc)
    if intern and (not grad or intern.start() < grad.start()):
        return "internship"
    if grad:
        return "new_grad"
    return None


def _window(match) -> tuple[tuple[int, int], tuple[int, int]]:
    """(first, last) month a matched date can mean; a bare year means all of it."""
    word, year = (match.group(1) or "").lower(), int(match.group(2))
    first, last = _SEASONS.get(word) or (
        (_MONTHS[word[:3]],) * 2 if word[:3] in _MONTHS else (1, 12)
    )
    return (year, first), (year, last)


def _grad_statement(text: str):
    """The first sentence that states a graduation window, as (lowercase, windows)."""
    for sentence in _sentences(text):
        low = sentence.lower()
        if "graduat" not in low and "class of" not in low:
            continue
        windows = [_window(m) for m in _DATE_RE.finditer(sentence)]
        if windows:
            return low, windows
    return None


def _covers(low: str, windows: list, grad: tuple[int, int]) -> bool:
    start = min(first for first, _ in windows)
    end = max(last for _, last in windows)
    if re.search(r"or later|or after|and beyond|no earlier than", low):
        return grad >= start
    if re.search(r"or earlier|or before|no later than|graduat\w*\s+(?:date\s+)?(?:by|before)\b", low):
        return grad <= end
    if (len(windows) >= 2 and " or " not in low
            and re.search(r"\b(between|from|through|until)\b|\bto\b|[-–—]\s*(?:\w+\s+)?20\d\d", low)):
        return start <= grad <= end
    # A list of alternatives ("December 2026 or Spring 2027"): one must contain it.
    return any(first <= grad <= last for first, last in windows)


def _years_required(description: str) -> int | None:
    """Largest minimum of required experience, ignoring preferred/plus wording."""
    worst = None
    for sentence in _sentences(description):
        low = sentence.lower()
        if "experience" not in low and "exp." not in low:
            continue
        if _SOFTENERS.search(low):
            continue
        match = _YEARS.search(low)
        if match:
            years = int(match.group(1))
            worst = years if worst is None else max(worst, years)
    return worst


def _advanced_degree_required(description: str) -> str | None:
    for sentence in _sentences(description):
        low = sentence.lower()
        if _ADVANCED_DEGREE.search(low) and "bachelor" not in low and not _SOFTENERS.search(low):
            return sentence[:80]
    return None


def _age_days(posted_at: str | None, now: datetime) -> int | None:
    if not posted_at:
        return None
    try:
        when = datetime.fromisoformat(posted_at.replace("Z", "")[:19])
    except ValueError:
        return None
    return (now - when).days


def evaluate(job: JobPosting, settings: dict, now: datetime | None = None) -> FilterResult:
    now = now or datetime.now()
    rules = settings.get("filters", {})
    grad = _parse_grad(settings.get("graduation"))
    title, description = job.title or "", job.description or ""
    reasons: list[str] = []
    rejected = False
    unclear: list[str] = []

    def reject(message: str) -> None:
        nonlocal rejected
        rejected = True
        reasons.append(f"Rejected: {message}")

    def listed(name: str) -> list:
        """Entries of an optional list filter; "*" means none, i.e. unfiltered."""
        value = rules.get(name, [])
        return [] if is_wildcard(value) else value

    # Title: seniority and engineering relevance.
    seniority = _SENIORITY.search(title) or _ROMAN.search(title)
    if seniority:
        reject(f"seniority title ({seniority.group(0)})")
    if not _ENGINEERING.search(title) or _NOT_ENGINEERING.search(title):
        reject("not an engineering title")

    family = _family(title, description)
    reasons.append(f"Role family: {family}")
    families = rules.get("role_families", [])
    if not is_wildcard(families) and family not in families:
        reject(f"role family '{family}' is disabled")

    level = _level(job)
    allowed = rules.get("employment_types", ["internship", "new_grad"])
    any_level = is_wildcard(allowed)
    if level:
        reasons.append(f"Level: {level}")
        if not any_level and level not in allowed:
            reject(f"level '{level}' is not wanted")
    elif any_level:
        reasons.append("Level: not stated (any level accepted)")

    # Requirements stated in the description.
    years = _years_required(description)
    if years is not None and years >= 2:
        reject(f"requires {years}+ years of experience")
    degree = _advanced_degree_required(description)
    if degree:
        reject("requires an advanced degree")

    # Without a configured graduation date there is nothing to compare against,
    # so the graduation rules are skipped rather than guessed.
    statement = _grad_statement(f"{title}\n{description}") if grad else None
    if statement:
        low, dates = statement
        if _covers(low, dates, grad):
            reasons.append("Graduation window includes the configured graduation date")
        else:
            reject("stated graduation window excludes the configured graduation date")

    if grad and level == "internship":
        title_years = [int(y) for y in re.findall(r"\b(20\d\d)\b", title)]
        summers = [int(y) for y in re.findall(r"summer\s*(?:of\s*)?(20\d\d)", description, re.I)]
        years_named = title_years or summers
        if years_named and min(years_named) > grad[0]:
            reject(f"internship is for {min(years_named)}, after graduation")

    # Configured filters.
    lowered = title.lower()
    include = [t.lower() for t in listed("title_include")]
    if include and not any(t in lowered for t in include):
        reject("title matches none of title_include")
    excluded = [t for t in listed("title_exclude") if t.lower() in lowered]
    if excluded:
        reject(f"title matches excluded term '{excluded[0]}'")
    locations = [loc.lower() for loc in listed("locations")]
    if locations and job.location and not any(loc in job.location.lower() for loc in locations):
        reject("location outside the configured locations")
    workplace = listed("workplace")
    if workplace and job.workplace_type and job.workplace_type not in workplace:
        reject(f"workplace '{job.workplace_type}' is not wanted")
    age = _age_days(job.posted_at, now)
    max_age = rules.get("max_age_days", 45)
    if age is not None and not is_wildcard(max_age) and age > max_age:
        reject(f"posted {age} days ago")

    # Uncertainty: never a reject.
    if not description.strip():
        unclear.append("no description to check requirements against")
        if level is None and not any_level:
            unclear.append("level not determinable without a description")
    elif level is None and not any_level:
        reject("no internship or early-career signal in the posting")
    if grad and not statement and not rejected:
        unclear.append("no graduation statement")
    reasons.extend(f"Unclear: {item}" for item in unclear)

    if rejected:
        return FilterResult(False, "ineligible", family, level, 0, reasons)

    eligibility = "unclear" if unclear else "eligible"
    score = 50
    score += 15 if level else 0
    score += 10 if eligibility == "eligible" else -10
    score += 10 if family != "general" else 0
    watch = {w.casefold() for w in settings.get("watchlist", [])}
    if job.company.casefold() in watch:
        score += 10
        reasons.append("Company is on the watchlist")
    fresh = settings.get("urgency", {}).get("fresh_posting_days", 3)
    if age is not None and age <= fresh:
        score += 5
    score = max(0, min(100, score))
    reasons.append(f"Accepted as {eligibility} with score {score}")
    return FilterResult(True, eligibility, family, level, score, reasons)
