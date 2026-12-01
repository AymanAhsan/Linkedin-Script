"""Read the selected outreach workspace without modifying its database."""

import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys


def snapshot(workspace, job_id=None):
    from jobs import review
    from jobs.contacts import company_contacts, search_links
    from jobs.models import company_key
    from jobs.settings import load_settings

    result = {
        "prospects": [], "jobs": [], "reviewOrder": [], "events": [], "watchlist": [],
        "contactFacts": [], "card": None, "settingsError": None,
        "databaseExists": False, "hasOutreachConfig": (workspace / "config.json").is_file(),
        "hasJobsConfig": (workspace / "jobs_config.json").is_file(),
    }
    try:
        settings = load_settings(workspace / "jobs_config.json")
    except (OSError, ValueError) as exc:
        settings = None
        result["settingsError"] = str(exc)

    database = workspace / "state.db"
    result["databaseExists"] = database.is_file()
    if not result["databaseExists"]:
        if settings:
            result["watchlist"] = [
                {"company": name, "jobs": [], "people": [], "links": search_links(name, None, settings)}
                for name in settings.get("watchlist", [])
            ]
        return result

    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
        }
        if "prospects" in tables:
            result["prospects"] = [
                dict(row) for row in conn.execute("SELECT * FROM prospects ORDER BY id DESC")
            ]
        if "jobs" not in tables:
            if settings:
                result["watchlist"] = [
                    {"company": name, "jobs": [], "people": [], "links": search_links(name, None, settings)}
                    for name in settings.get("watchlist", [])
                ]
            return result

        result["jobs"] = [dict(row) for row in conn.execute(
            "SELECT id, company, company_key, title, location, url, status, eligibility, score, "
            "source, deadline, first_seen_at FROM jobs ORDER BY score DESC, id DESC"
        )]
        result["events"] = [dict(row) for row in conn.execute(
            "SELECT e.id, e.job_id, e.outreach_id, e.event, e.at, e.note, o.prospect_id, "
            "p.name, p.company, p.profile_url, j.title AS job_title, j.company AS job_company "
            "FROM job_events e LEFT JOIN outreach o ON o.id = e.outreach_id "
            "LEFT JOIN prospects p ON p.id = o.prospect_id LEFT JOIN jobs j ON j.id = e.job_id "
            "ORDER BY e.at DESC, e.id DESC"
        )]
        result["contactFacts"] = [dict(row) for row in conn.execute(
            "SELECT prospect_id, company, verified, kind, ccny, mutual, team "
            "FROM contact_facts ORDER BY verified DESC, id DESC"
        )]
        if settings is None:
            return result
        now = datetime.now()
        result["reviewOrder"] = [row["id"] for row in review.queue_order(conn, settings, now)]
        if job_id is not None:
            rows = review.queue_order(conn, settings, now, job_id)
            if rows:
                card = review.job_card(conn, rows[0], settings, now)
                card["job"] = dict(card["job"])
                if card["duplicate"] is not None:
                    card["duplicate"] = dict(card["duplicate"])
                result["card"] = card
        for name in settings.get("watchlist", []):
            key = company_key(name, settings.get("company_aliases"))
            jobs = [job for job in result["jobs"]
                    if job["company_key"] == key and job["status"] in ("new", "review")]
            people = company_contacts(conn, key)
            for person in people:
                person.pop("_row", None)
            result["watchlist"].append({
                "company": name, "jobs": jobs, "people": people,
                "links": search_links(name, None, settings) if not people else [],
            })
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--job", type=int)
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    sys.path.insert(0, str(workspace))
    print(json.dumps(snapshot(workspace, args.job), ensure_ascii=False))


if __name__ == "__main__":
    main()
