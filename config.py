import json
import os
import random
import string
import sys
from pathlib import Path
from urllib.parse import quote

base_url = "https://www.linkedin.com/search/results/people/?keywords="

def link_builder(target_companies, titles, connected=False):
    """
    Builds a list of LinkedIn search URLs based on target companies and job titles.

    Args:
        target_companies (list): List of target company names.
        titles (list): List of job titles.
    Returns:
        str: A LinkedIn search URL.
    """

    url = base_url

    if target_companies and titles:
        # Create a search query for each combination of company and title
        search_queries = [f"{title} {company}" for company in target_companies for title in titles]
        # Join the queries with ' OR ' to create a single search string
        search_string = " OR ".join(search_queries)
        url += quote(search_string)

    if connected:
        url += "&connectionOf=me"
    return url


_FIRST_DEGREE_SEARCH_TEMPLATE = (
    "https://www.linkedin.com/search/results/people/"
    "?keywords={keywords}&origin=GLOBAL_SEARCH_HEADER&network=%5B%22F%22%5D"
    "&page={page}&spellCorrectionEnabled=true&prioritizeMessage=false"
)


def first_degree_search_url(keywords: str, page: int = 1) -> str:
    """Search URL for 1st-degree connections matching `keywords`.

    network=%5B%22F%22%5D is LinkedIn's own "1st degree connections" filter
    (network=["F"] URL-encoded) -- the same one the search UI's "Connections"
    checkbox sets -- so this only ever surfaces people already connected,
    never a fresh Connect target.
    """
    return _FIRST_DEGREE_SEARCH_TEMPLATE.format(keywords=quote(keywords), page=page)

# ---------------------------------------------------------------------------
# Settings loading and validation
#
# Everything here is pure (no cli / db / browser imports) so cli.py, db.py and
# browser_actions.py can all share it without a circular import. cli.load_config
# stays the entry point the rest of the code (and the tests) call.
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent
CONFIG_ENV = "CONFIG_PATH"
STATE_DB_ENV = "STATE_DB"
# Same file jobs/store.py DEFAULT_DB points at, and the same place state.db has
# always lived when the tool is run from the repo root.
DEFAULT_STATE_DB = REPO_ROOT / "state.db"

# Project rule: cap connection requests at 5-10/day. The config can ask for
# fewer, never more.
MAX_DAILY_CONNECTIONS = 10
DEFAULT_DAILY_CONNECTIONS = 10
DEFAULT_DAILY_MESSAGES = 5
DEFAULT_WAIT_DAYS = 2
DEFAULT_SEARCH_KEYWORDS = "Engineer"

# The only placeholders message_template may use; browser_actions fills exactly these.
TEMPLATE_FIELDS = ("first_name", "company")


def render_message(template: str, **fields) -> str:
    """Fill a message_template. The one place that pairs the allowed fields
    (TEMPLATE_FIELDS, checked at config load) with what callers supply: add a new
    placeholder here and at the call sites together."""
    missing = [f for f in TEMPLATE_FIELDS if f not in fields]
    extra = [f for f in fields if f not in TEMPLATE_FIELDS]
    if missing or extra:
        raise ValueError(f"render_message fields mismatch: missing={missing} extra={extra}")
    return template.format(**fields)

# Gaps in seconds, as (low, high). These are also the floors: a config may make
# a gap longer, never shorter.
PACING_FLOORS = {
    "action_gap_seconds": (20, 60),   # between connection requests / messages
    "page_gap_seconds": (2, 5),       # between search-result pages
    "search_gap_seconds": (3, 8),     # between per-job people searches
    "company_gap_seconds": (5, 15),   # between employers in job-sequence
}

DEFAULT_TIMEZONE = "America/New_York"
DEFAULT_VIEWPORT = {"width": 1920, "height": 1080}
DEFAULT_CHANNEL = "chrome"
_VIEWPORT_BOUNDS = {"width": (800, 7680), "height": (600, 4320)}


class ConfigError(SystemExit):
    """A config problem. Subclasses SystemExit so the CLI prints the message
    and exits non-zero instead of dumping a traceback."""


class ConfigNotFoundError(ConfigError):
    """config.json does not exist."""


_warned: set[str] = set()


def _warn(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        print(f"WARNING: {message}", file=sys.stderr)


def config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser().resolve()
    return REPO_ROOT / "config.json"


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_template(template) -> None:
    """Reject a message_template that would fail mid-run in str.format."""
    if not isinstance(template, str) or not template.strip():
        raise ConfigError("config: message_template must be a non-empty string.")
    try:
        fields = [f for _, f, _, _ in string.Formatter().parse(template) if f is not None]
    except ValueError as exc:
        raise ConfigError(f"config: message_template is not a valid template ({exc}). "
                          "Write a literal brace as {{ or }}.") from None
    for field in fields:
        if field not in TEMPLATE_FIELDS:
            shown = "{" + field + "}"
            allowed = ", ".join("{" + f + "}" for f in TEMPLATE_FIELDS)
            raise ConfigError(f"config: message_template uses unknown placeholder {shown}. "
                              f"Only {allowed} are supported.")


def validate_config(cfg: dict) -> dict:
    if not isinstance(cfg, dict):
        raise ConfigError("config: the top level must be a JSON object.")
    for key in ("target_companies", "titles"):
        value = cfg.get(key)
        if value is not None and not (
            isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)
        ):
            raise ConfigError(f"config: {key} must be a list of non-empty strings.")
    if "message_template" in cfg:
        validate_template(cfg["message_template"])
    for key in ("daily_connection_limit", "daily_message_limit"):
        if key in cfg and not (_is_int(cfg[key]) and cfg[key] >= 0):
            raise ConfigError(f"config: {key} must be a whole number, 0 or more.")
    if "wait_days_before_message" in cfg and not (
        _is_number(cfg["wait_days_before_message"]) and cfg["wait_days_before_message"] >= 0
    ):
        raise ConfigError("config: wait_days_before_message must be a number, 0 or more.")
    if cfg.get("find_users") is not None and not (_is_int(cfg["find_users"]) and cfg["find_users"] >= 1):
        raise ConfigError("config: find_users must be a whole number, 1 or more (or null).")
    if "connected" in cfg and not isinstance(cfg["connected"], bool):
        raise ConfigError("config: connected must be true or false.")
    if "connection_search_keywords" in cfg and not (
        isinstance(cfg["connection_search_keywords"], str) and cfg["connection_search_keywords"].strip()
    ):
        raise ConfigError("config: connection_search_keywords must be a non-empty string.")
    if cfg.get("state_db_path") is not None and not (
        isinstance(cfg["state_db_path"], str) and cfg["state_db_path"].strip()
    ):
        raise ConfigError("config: state_db_path must be a non-empty string path.")
    for name in PACING_FLOORS:  # validates the shape; clamping happens at use
        pacing_range(cfg, name, warn=False)
    browser_settings(cfg)
    return cfg


def read_config() -> dict:
    """Read and validate the config file (CONFIG_PATH, else repo-root config.json)."""
    path = config_path()
    if not path.is_file():
        raise ConfigNotFoundError(
            f"config.json not found at {path} - copy config.example.json to "
            "config.json and edit it (or point CONFIG_PATH at your config file)."
        )
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from None
    except OSError as exc:
        raise ConfigError(f"Could not read {path}: {exc}") from None
    return validate_config(cfg)


def require_keys(cfg: dict, *keys: str) -> None:
    """Fail with a readable message if a setting this command needs is absent/empty."""
    missing = [k for k in keys if not cfg.get(k)]
    if missing:
        raise ConfigError(
            f"{config_path()} is missing required setting(s): {', '.join(missing)}. "
            "See config.example.json for the expected format."
        )


def daily_connection_limit(cfg: dict) -> int:
    limit = cfg.get("daily_connection_limit", DEFAULT_DAILY_CONNECTIONS)
    if limit > MAX_DAILY_CONNECTIONS:
        _warn(f"daily_connection_limit {limit} exceeds the safety cap; "
              f"using {MAX_DAILY_CONNECTIONS}.")
        return MAX_DAILY_CONNECTIONS
    return limit


def daily_message_limit(cfg: dict) -> int:
    return cfg.get("daily_message_limit", DEFAULT_DAILY_MESSAGES)


def wait_days_before_message(cfg: dict):
    return cfg.get("wait_days_before_message", DEFAULT_WAIT_DAYS)


def pacing_range(cfg: dict, name: str, warn: bool = True) -> tuple[float, float]:
    """(low, high) seconds for a gap, never below today's minimums."""
    floor_lo, floor_hi = PACING_FLOORS[name]
    pacing = cfg.get("pacing")
    if pacing is None:
        return float(floor_lo), float(floor_hi)
    if not isinstance(pacing, dict):
        raise ConfigError("config: pacing must be an object.")
    unknown = sorted(set(pacing) - set(PACING_FLOORS))
    if unknown:
        raise ConfigError(f"config: unknown pacing setting(s): {', '.join(unknown)}. "
                          f"Known: {', '.join(PACING_FLOORS)}.")
    if name not in pacing:
        return float(floor_lo), float(floor_hi)
    value = pacing[name]
    if not (isinstance(value, list) and len(value) == 2
            and all(_is_number(v) and v >= 0 for v in value) and value[0] <= value[1]):
        raise ConfigError(f"config: pacing.{name} must be [low, high] seconds with low <= high.")
    lo, hi = max(value[0], floor_lo), max(value[1], floor_hi)
    if warn and (lo, hi) != tuple(value):
        _warn(f"pacing.{name} {value} is below the minimum gap; using [{lo}, {hi}].")
    return float(lo), float(hi)


def jitter(cfg: dict, name: str) -> float:
    """A fresh random gap, in seconds, within the (floored) configured range."""
    return random.uniform(*pacing_range(cfg, name))


def browser_settings(cfg: dict) -> dict:
    """Validated browser block: timezone_id, viewport, channel.

    locale is deliberately absent: every LinkedIn selector matches English UI
    text, so it is pinned to en-US in browser_actions and cannot be configured.
    """
    block = cfg.get("browser")
    if block is None:
        block = {}
    if not isinstance(block, dict):
        raise ConfigError("config: browser must be an object.")
    unknown = sorted(set(block) - {"timezone_id", "viewport", "channel"})
    if unknown:
        raise ConfigError(
            f"config: unknown browser setting(s): {', '.join(unknown)}. Supported: "
            "timezone_id, viewport, channel (locale is fixed to en-US)."
        )
    tz = block.get("timezone_id", DEFAULT_TIMEZONE)
    channel = block.get("channel", DEFAULT_CHANNEL)
    for label, value in (("timezone_id", tz), ("channel", channel)):
        if not (isinstance(value, str) and value.strip()):
            raise ConfigError(f"config: browser.{label} must be a non-empty string.")
    viewport = dict(DEFAULT_VIEWPORT)
    given = block.get("viewport")
    if given is not None:
        if not (isinstance(given, dict) and set(given) == {"width", "height"}):
            raise ConfigError('config: browser.viewport must look like {"width": 1920, "height": 1080}.')
        for side, (lo, hi) in _VIEWPORT_BOUNDS.items():
            if not (_is_int(given[side]) and lo <= given[side] <= hi):
                raise ConfigError(f"config: browser.viewport.{side} must be a whole number "
                                  f"between {lo} and {hi}.")
        viewport = {"width": given["width"], "height": given["height"]}
    return {"timezone_id": tz, "viewport": viewport, "channel": channel}


def state_db_path(cfg: dict | None = None) -> str:
    """Absolute path of the SQLite queue: env STATE_DB, else config state_db_path,
    else repo-root state.db. Relative paths resolve against the repo root."""
    raw = os.environ.get(STATE_DB_ENV) or (cfg or {}).get("state_db_path")
    if not raw:
        return str(DEFAULT_STATE_DB)
    path = Path(raw).expanduser()
    return str(path if path.is_absolute() else REPO_ROOT / path)


def default_state_db() -> str:
    """state_db_path for callers that have no config in hand (db.py defaults).
    A missing config file just means the default location."""
    try:
        cfg = read_config()
    except ConfigNotFoundError:
        cfg = None
    return state_db_path(cfg)
