"""Settings: built-in defaults with jobs_config.json deep-merged over them."""

import copy
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = REPO_ROOT / "jobs_config.json"

DEFAULT_RESUME_DIR = "~/OneDrive/Documents/ChatGPT/internship/Tailored Resumes"

_RESUME_NAMES = {
    "backend": "Backend_SWE",
    "product": "Product_Engineer",
    "applied_ai": "Applied_AI_Engineer",
    "developer_tools": "Developer_Tools_DevEx",
    "platform": "Platform_Infrastructure",
    "security": "Security_Engineering",
    "ml": "ML_Engineering",
}
RESUME_FILES = {
    family: f"Ayman_Ahsan_{name}_Resume.docx" for family, name in _RESUME_NAMES.items()
}
RESUME_FILES["general"] = RESUME_FILES["backend"]

DEFAULTS = {
    "graduation": "2027-12",
    "ccny_names": ["CCNY", "City College of New York", "City College"],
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
        "title_exclude": ["high school"],
    },
    "high_fit_score": 70,
    "urgency": {
        "near_deadline_days": 7,
        "fresh_posting_days": 3,
        "fast_moving_companies": [],
    },
    "company_aliases": {"Citigroup": "Citi"},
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
    "resume_dir": DEFAULT_RESUME_DIR,
    "resumes": RESUME_FILES,
    "projects": {
        "backend": "DocFi",
        "platform": "DocFi",
        "developer_tools": "CodeRelay",
        "security": "Scanity",
        "applied_ai": "Scanity",
        "product": None,
        "ml": None,
        "general": "DocFi",
    },
    "sender_name": "Ayman",
    "school_short": "CCNY",
    "connection_note_limit": 300,
    "follow_up_days": 7,
    "notify": {"enabled": True},
    "max_notifications_per_run": 5,
    "sync_interval_minutes": 60,
    "priority_window_days": 3,
    "pause_rotation_for_new_openings": True,
}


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
    a malformed one raises, because silently ignoring it hides a typo."""
    target = Path(path) if path else DEFAULT_PATH
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("jobs_config.json must contain a JSON object")
    return _merge(DEFAULTS, raw)
