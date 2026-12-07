"""Settings: built-in defaults with jobs_config.json deep-merged over them."""

import copy
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = REPO_ROOT / "jobs_config.json"

DEFAULTS = {
    # Identity: empty by default, so drafts stay generic until jobs_config.json
    # says who is writing. graduation is "YYYY-MM"; None skips the graduation rules.
    "graduation": None,
    "college_names": [],
    "filters": {
        "role_families": [
            "backend", "platform", "developer_tools", "product",
            "applied_ai", "ml", "security", "general",
        ],
        "employment_types": ["internship", "new_grad"],
        "locations": [],
        "workplace": [],
        "max_age_days": 45,
        "title_include": [],
        "title_exclude": [],
    },
    "high_fit_score": 70,
    "urgency": {
        "near_deadline_days": 7,
        "fresh_posting_days": 3,
        "fast_moving_companies": [],
    },
    "company_aliases": {},
    "sources": {
        "greenhouse": [],
        "lever": [],
        "gmail": {
            "enabled": False,
            "label": "job-alerts",
            "credentials_file": "~/.linkedin-outreach/gmail_client.json",
            "token_file": "~/.linkedin-outreach/gmail_token.json",
            "max_messages": 50,
        },
    },
    "watchlist": [],
    "resume_dir": "",
    "resumes": {},
    "projects": {},
    "sender_name": "",
    "school_short": "",
    # Optional message wording overrides; see jobs/drafts.py for the keys.
    "templates": {},
    "connection_note_limit": 300,
    "follow_up_days": 7,
    "notify": {"enabled": True},
    "max_notifications_per_run": 5,
    "sync_interval_minutes": 60,
    "priority_window_days": 3,
    "pause_rotation_for_new_openings": True,
}


WILDCARD = "*"

# The only settings that accept "*". Everything else is a name, a number or a
# source the tool cannot guess, so "*" there is refused.
WILDCARD_FIELDS = frozenset(
    f"filters.{name}" for name in (
        "role_families", "employment_types", "locations", "workplace",
        "title_include", "title_exclude", "max_age_days",
    )
)


def is_wildcard(value) -> bool:
    """True for "*" or a list containing it: that filter is switched off."""
    return value == WILDCARD or (isinstance(value, list) and WILDCARD in value)


def _reject_stray_wildcards(value, path: str = "") -> None:
    """Raise ValueError for a "*" anywhere outside WILDCARD_FIELDS."""
    if path in WILDCARD_FIELDS:
        return
    if value == WILDCARD:
        allowed = ", ".join(sorted(WILDCARD_FIELDS))
        raise ValueError(f'"*" is not allowed in {path}; only these accept it: {allowed}')
    if isinstance(value, dict):
        for key, item in value.items():
            if key == WILDCARD:
                _reject_stray_wildcards(key, path or "the top level")
            _reject_stray_wildcards(item, f"{path}.{key}" if path else key)
    elif isinstance(value, list):
        for item in value:
            _reject_stray_wildcards(item, path)


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def load_settings(path=None) -> dict:
    """Defaults merged with jobs_config.json. A missing file means defaults;
    a malformed one raises, because silently ignoring it hides a typo.
    So does "*" in a setting that cannot be left open."""
    target = Path(path) if path else DEFAULT_PATH
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("jobs_config.json must contain a JSON object")
    _reject_stray_wildcards(raw)
    merged = _merge(DEFAULTS, raw)
    # "College_names" is the legacy spelling of "college_names". Whichever the
    # file supplies wins; the canonical key is the only one downstream sees.
    legacy = merged.pop("College_names", None)
    if "college_names" not in raw and legacy is not None:
        merged["college_names"] = legacy
    return merged


def college_names(settings: dict) -> list[str]:
    """Configured college names, accepting the legacy "College_names" spelling."""
    names = settings.get("college_names")
    if not names:
        names = settings.get("College_names")
    return [n for n in (names or []) if n]


def school_label(settings: dict) -> str:
    """Short school name for messages: school_short, else the first college name."""
    short = (settings.get("school_short") or "").strip()
    if short:
        return short
    names = college_names(settings)
    return names[0] if names else ""
