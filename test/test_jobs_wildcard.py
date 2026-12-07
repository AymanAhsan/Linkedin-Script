"""'*' switches a jobs_config filter off; anywhere else it is an error."""

import json
from datetime import datetime

import pytest

from jobs.filters import evaluate
from jobs.models import JobPosting
from jobs.settings import load_settings

NOW = datetime(2026, 11, 28)
STARS = ["*", ["*"]]


def posting(**over):
    fields = {
        "source": "manual", "company": "Acme", "title": "Software Engineer Intern",
        "url": "https://example.test/1", "location": "Austin, TX",
        "workplace_type": "onsite", "posted_at": "2026-11-27T00:00:00",
        "description": "Internship for students graduating in December 2027.",
    }
    return JobPosting(**{**fields, **over})


def settings_with(tmp_path, raw):
    path = tmp_path / "jobs_config.json"
    base = {"graduation": "2027-12", "filters": {"title_exclude": ["high school"]}}
    if isinstance(raw.get("filters"), dict):
        raw = {**raw, "filters": {**base["filters"], **raw["filters"]}}
    path.write_text(json.dumps({**base, **raw}), encoding="utf-8")
    return load_settings(path)


# Each narrow value rejects the posting; "*" in the same field must accept it.
@pytest.mark.parametrize("field, narrow, job", [
    ("role_families", ["security"], posting()),
    ("employment_types", ["new_grad"], posting()),
    ("locations", ["new york"], posting()),
    ("workplace", ["remote"], posting()),
    ("title_include", ["backend"], posting()),
    ("title_exclude", ["intern"], posting()),
    ("max_age_days", 45, posting(posted_at="2020-01-01T00:00:00")),
])
@pytest.mark.parametrize("star", STARS)
def test_star_switches_one_filter_off(tmp_path, field, narrow, job, star):
    narrowed = settings_with(tmp_path, {"filters": {field: narrow}})
    assert not evaluate(job, narrowed, NOW).accepted
    opened = settings_with(tmp_path, {"filters": {field: star}})
    assert evaluate(job, opened, NOW).accepted


def test_star_beside_other_entries_still_means_unfiltered(tmp_path):
    cfg = settings_with(tmp_path, {"filters": {"locations": ["new york", "*"]}})
    assert evaluate(posting(), cfg, NOW).accepted


def test_title_exclude_star_also_drops_the_default_exclusion(tmp_path):
    job = posting(title="High School Software Engineer Intern")
    assert not evaluate(job, settings_with(tmp_path, {}), NOW).accepted
    cfg = settings_with(tmp_path, {"filters": {"title_exclude": "*"}})
    assert evaluate(job, cfg, NOW).accepted


@pytest.mark.parametrize("star", STARS)
def test_any_level_admits_a_posting_without_early_career_wording(tmp_path, star):
    job = posting(title="Software Engineer", description="Build services with our team.")
    assert not evaluate(job, settings_with(tmp_path, {}), NOW).accepted
    cfg = settings_with(tmp_path, {"filters": {"employment_types": star}})
    result = evaluate(job, cfg, NOW)
    assert result.accepted and result.level is None


def test_any_level_does_not_flag_a_missing_level_as_unclear(tmp_path):
    job = posting(title="Software Engineer", description="")
    cfg = settings_with(tmp_path, {"filters": {"employment_types": "*"}})
    reasons = evaluate(job, cfg, NOW).reasons
    assert "Unclear: no description to check requirements against" in reasons
    assert not any("level not determinable" in reason for reason in reasons)


@pytest.mark.parametrize("title, description, why", [
    ("Senior Software Engineer", "Build services.", "seniority title"),
    ("Marketing Intern", "Internship in marketing.", "not an engineering title"),
    ("Software Engineer Intern", "Requires 3+ years of experience.", "years of experience"),
    ("Software Engineer Intern", "A PhD is required.", "advanced degree"),
    ("Software Engineer Intern", "For students graduating in May 2026.", "graduation window"),
])
def test_built_in_rules_survive_every_filter_being_open(tmp_path, title, description, why):
    everything = {field: "*" for field in (
        "role_families", "employment_types", "locations", "workplace",
        "title_include", "title_exclude", "max_age_days")}
    cfg = settings_with(tmp_path, {"filters": everything})
    result = evaluate(posting(title=title, description=description), cfg, NOW)
    assert not result.accepted
    assert any(why in reason for reason in result.reasons)


@pytest.mark.parametrize("raw, named", [
    ({"graduation": "*"}, "graduation"),
    ({"sender_name": "*"}, "sender_name"),
    ({"College_names": ["CCNY", "*"]}, "College_names"),
    ({"college_names": ["CCNY", "*"]}, "college_names"),
    ({"filters": "*"}, "filters"),
    ({"high_fit_score": "*"}, "high_fit_score"),
    ({"company_aliases": {"Citigroup": "*"}}, "company_aliases.Citigroup"),
    ({"company_aliases": {"*": "Citi"}}, "company_aliases"),
    ({"sources": {"greenhouse": "*"}}, "sources.greenhouse"),
    ({"sources": {"lever": [{"company": "A", "site": "*"}]}}, "sources.lever.site"),
    ({"sources": {"gmail": {"enabled": "*"}}}, "sources.gmail.enabled"),
    ({"sources": {"gmail": {"label": "*"}}}, "sources.gmail.label"),
])
def test_star_is_refused_everywhere_else(tmp_path, raw, named):
    with pytest.raises(ValueError) as caught:
        settings_with(tmp_path, raw)
    assert f'"*" is not allowed in {named};' in str(caught.value)


def test_an_asterisk_inside_ordinary_text_is_left_alone(tmp_path):
    cfg = settings_with(tmp_path, {"filters": {"title_exclude": ["c*"]}, "sender_name": "A*"})
    assert cfg["sender_name"] == "A*"
