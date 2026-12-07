"""Config loading: location, validation, safety cap and pacing floors."""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import cli
from jobs import store

VALID = {
    "target_companies": ["Example Corp"],
    "titles": ["Software Engineer"],
    "message_template": "Hi {first_name}, how is {company}?",
}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.delenv("CONFIG_PATH", raising=False)
    monkeypatch.delenv("STATE_DB", raising=False)
    config._warned.clear()


def write(tmp_path, data, name="cfg.json"):
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_missing_file_gives_friendly_error(tmp_path, monkeypatch):
    missing = tmp_path / "nope.json"
    monkeypatch.setenv("CONFIG_PATH", str(missing))
    with pytest.raises(SystemExit) as exc:
        cli.load_config()
    message = str(exc.value)
    assert "config.json not found at" in message and "nope.json" in message
    assert "config.example.json" in message


def test_config_path_override(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_PATH", str(write(tmp_path, VALID)))
    assert cli.load_config()["target_companies"] == ["Example Corp"]


def test_default_path_is_repo_root_config_json():
    assert config.config_path() == config.REPO_ROOT / "config.json"


def test_example_config_is_valid_and_complete():
    example = json.loads((config.REPO_ROOT / "config.example.json").read_text(encoding="utf-8"))
    config.validate_config(example)
    for key in ("target_companies", "titles", "message_template"):
        assert example[key]


@pytest.mark.parametrize("template,bad", [
    ("Hi {first_name}, {name}?", "{name}"),
    ("Hi {}", "{}"),
    ("Hi {first_name.upper}", "{first_name.upper}"),
])
def test_bad_template_placeholder_named_in_error(tmp_path, monkeypatch, template, bad):
    monkeypatch.setenv("CONFIG_PATH", str(write(tmp_path, {**VALID, "message_template": template})))
    with pytest.raises(SystemExit) as exc:
        cli.load_config()
    assert bad in str(exc.value) and "{first_name}" in str(exc.value)


def test_unbalanced_template_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_PATH", str(write(tmp_path, {**VALID, "message_template": "Hi {first_name"})))
    with pytest.raises(SystemExit):
        cli.load_config()


def test_required_keys_checked_when_a_command_needs_them(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_PATH", str(write(tmp_path, {"titles": []})))
    loaded = cli.load_config()  # loading alone is fine
    with pytest.raises(SystemExit) as exc:
        config.require_keys(loaded, "target_companies", "titles", "message_template")
    assert "target_companies, titles, message_template" in str(exc.value)


def test_connection_limit_is_clamped_with_warning(capsys):
    assert config.daily_connection_limit({"daily_connection_limit": 50}) == 10
    assert "daily_connection_limit" in capsys.readouterr().err
    assert config.daily_connection_limit({"daily_connection_limit": 8}) == 8
    assert config.daily_connection_limit({}) == config.DEFAULT_DAILY_CONNECTIONS == 10
    assert capsys.readouterr().err == ""


def test_pacing_cannot_go_below_floor(capsys):
    assert config.pacing_range({}, "action_gap_seconds") == (20, 60)
    assert config.pacing_range({"pacing": {"action_gap_seconds": [1, 2]}}, "action_gap_seconds") == (20, 60)
    assert "below the minimum" in capsys.readouterr().err
    # Longer gaps are honored.
    assert config.pacing_range({"pacing": {"page_gap_seconds": [10, 30]}}, "page_gap_seconds") == (10, 30)
    for _ in range(50):
        assert 5 <= config.jitter({"pacing": {"company_gap_seconds": [1, 2]}}, "company_gap_seconds") <= 15


def test_bad_pacing_is_rejected():
    for bad in ({"nope": [1, 2]}, {"action_gap_seconds": [60, 20]}, {"action_gap_seconds": "slow"}):
        with pytest.raises(SystemExit):
            config.validate_config({**VALID, "pacing": bad})


def test_browser_settings_defaults_and_locale_locked():
    assert config.browser_settings({}) == {
        "timezone_id": "America/New_York",
        "viewport": {"width": 1920, "height": 1080},
        "channel": "chrome",
    }
    custom = config.browser_settings({"browser": {"timezone_id": "Europe/London",
                                                  "viewport": {"width": 1366, "height": 768}}})
    assert custom["timezone_id"] == "Europe/London" and custom["viewport"]["width"] == 1366
    with pytest.raises(SystemExit):
        config.browser_settings({"browser": {"locale": "fr-FR"}})


def test_state_db_default_matches_jobs_store_and_is_overridable(tmp_path, monkeypatch):
    assert config.state_db_path({}) == str(store.DEFAULT_DB)
    assert config.state_db_path({"state_db_path": str(tmp_path / "a.db")}) == str(tmp_path / "a.db")
    monkeypatch.setenv("STATE_DB", str(tmp_path / "b.db"))
    assert config.state_db_path({"state_db_path": str(tmp_path / "a.db")}) == str(tmp_path / "b.db")


def test_render_message_fills_every_allowed_field():
    out = config.render_message("Hi {first_name}, {article} {role} at {company}",
                                first_name="A", company="B", role="engineer")
    assert out == "Hi A, an engineer at B"
    assert config.render_message("{article} {role}", first_name="", company="", role="PM") == "a PM"
