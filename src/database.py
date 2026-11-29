"""SQLite persistence layer for historical job tracking."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from src.models import Job


# A posting is re-observed every day it stays open, and on most days nothing
# about it changes. Storing the full row (description included) per day grew
# the file past GitHub's 100 MB limit while holding ~4.6k distinct versions in
# ~40k rows. So each distinct version is stored once in job_versions, each
# daily sighting is a slim row in job_observations, and the `jobs` view
# rebuilds the original one-row-per-sighting table with the same ids and
# columns, so every read keeps working unchanged.
_VERSION_FIELDS = (
    "title", "company", "location", "url", "source", "description",
    "salary", "posted_date", "seniority", "category", "sector", "skills", "remote",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scrape_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date TEXT NOT NULL,
    run_timestamp TEXT NOT NULL,
    total_jobs INTEGER NOT NULL,
    source TEXT DEFAULT 'manual'
);

CREATE TABLE IF NOT EXISTS job_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    title TEXT,
    company TEXT,
    location TEXT,
    url TEXT,
    source TEXT,
    description TEXT,
    salary TEXT,
    posted_date TEXT,
    seniority TEXT,
    category TEXT,
    sector TEXT,
    skills TEXT,
    remote TEXT
);

CREATE TABLE IF NOT EXISTS job_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES scrape_runs(id),
    version_id INTEGER NOT NULL REFERENCES job_versions(id),
    url TEXT,
    scraped_at TEXT,
    UNIQUE(url, run_id)
);

CREATE INDEX IF NOT EXISTS idx_obs_run_id ON job_observations(run_id);
CREATE INDEX IF NOT EXISTS idx_obs_version_id ON job_observations(version_id);

CREATE VIEW IF NOT EXISTS jobs AS
SELECT o.id AS id, o.run_id AS run_id, v.title AS title, v.company AS company,
       v.location AS location, o.url AS url, v.source AS source,
       v.description AS description, v.salary AS salary,
       v.posted_date AS posted_date, o.scraped_at AS scraped_at,
       v.seniority AS seniority, v.category AS category, v.sector AS sector,
       v.skills AS skills, v.remote AS remote
FROM job_observations o JOIN job_versions v ON v.id = o.version_id;
"""


def _fingerprint(values: tuple) -> str:
    return hashlib.sha256(
        json.dumps(list(values), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _version_id(conn: sqlite3.Connection, values: tuple) -> int:
    fp = _fingerprint(values)
    row = conn.execute("SELECT id FROM job_versions WHERE fingerprint = ?", (fp,)).fetchone()
    if row:
        return row[0]
    cur = conn.execute(
        f"INSERT INTO job_versions (fingerprint, {', '.join(_VERSION_FIELDS)}) "
        f"VALUES (?, {', '.join('?' for _ in _VERSION_FIELDS)})",
        (fp, *values),
    )
    return cur.lastrowid


def _migrate_legacy_jobs_table(conn: sqlite3.Connection) -> bool:
    """Move a pre-normalisation `jobs` table into versions + observations.

    Lossless: ids, run ids, url and scraped_at stay on the observation, every
    other column is carried verbatim on the version, and the `jobs` view
    returns the same rows. Returns True when a migration ran.
    """
    row = conn.execute(
        "SELECT type FROM sqlite_master WHERE name = 'jobs'"
    ).fetchone()
    if not row or row[0] != "table":
        return False

    conn.execute("ALTER TABLE jobs RENAME TO jobs_legacy")
    conn.executescript(_SCHEMA)
    legacy = conn.execute(
        f"SELECT id, run_id, url, scraped_at, {', '.join(_VERSION_FIELDS)} "
        "FROM jobs_legacy ORDER BY id"
    )
    for r in legacy.fetchall():
        vid = _version_id(conn, tuple(r[f] for f in _VERSION_FIELDS))
        conn.execute(
            "INSERT INTO job_observations (id, run_id, version_id, url, scraped_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (r["id"], r["run_id"], vid, r["url"], r["scraped_at"]),
        )
    seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'jobs_legacy'").fetchone()
    if seq:
        conn.execute(
            "INSERT OR REPLACE INTO sqlite_sequence (name, seq) VALUES ('job_observations', ?)",
            (seq[0],),
        )
    conn.execute("DROP TABLE jobs_legacy")
    conn.execute("DELETE FROM sqlite_sequence WHERE name = 'jobs_legacy'")
    conn.commit()
    conn.execute("VACUUM")
    return True


def init_db(db_path: str = "data/jobs.db") -> sqlite3.Connection:
    """Create tables if needed, migrate a legacy layout, return a connection."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    if not _migrate_legacy_jobs_table(conn):
        conn.executescript(_SCHEMA)
    return conn


def save_run(conn: sqlite3.Connection, jobs: list[Job], source: str = "manual") -> int:
    """Save a scrape run and all its jobs. Keeps only one run per day."""
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")

    # Delete any existing runs for today (keep one run per day)
    existing = conn.execute(
        "SELECT id FROM scrape_runs WHERE run_date = ?", (today,)
    ).fetchall()
    for row in existing:
        conn.execute("DELETE FROM job_observations WHERE run_id = ?", (row["id"],))
        conn.execute("DELETE FROM scrape_runs WHERE id = ?", (row["id"],))

    cur = conn.execute(
        "INSERT INTO scrape_runs (run_date, run_timestamp, total_jobs, source) VALUES (?, ?, ?, ?)",
        (today, now.isoformat(), len(jobs), source),
    )
    run_id = cur.lastrowid

    for job in jobs:
        values = (
            job.title, job.company, job.location, job.url, job.source,
            job.description, job.salary, job.posted_date,
            job.seniority, job.category, job.sector,
            ", ".join(job.skills) if job.skills else "",
            job.remote,
        )
        conn.execute(
            "INSERT OR IGNORE INTO job_observations (run_id, version_id, url, scraped_at) "
            "VALUES (?, ?, ?, ?)",
            (run_id, _version_id(conn, values), job.url, job.scraped_at),
        )

    conn.commit()
    return run_id


def get_all_runs(conn: sqlite3.Connection) -> list[dict]:
    """Return all scrape runs, newest first."""
    rows = conn.execute(
        "SELECT * FROM scrape_runs ORDER BY run_timestamp DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def get_jobs_for_run(conn: sqlite3.Connection, run_id: int) -> list[Job]:
    """Load jobs for a specific run back into Job objects."""
    rows = conn.execute("SELECT * FROM jobs WHERE run_id = ?", (run_id,)).fetchall()
    jobs = []
    for r in rows:
        job = Job(
            title=r["title"] or "",
            company=r["company"] or "",
            location=r["location"] or "",
            url=r["url"] or "",
            source=r["source"] or "",
            description=r["description"] or "",
            salary=r["salary"] or "",
            posted_date=r["posted_date"] or "",
            scraped_at=r["scraped_at"] or "",
            seniority=r["seniority"] or "",
            category=r["category"] or "",
            sector=r["sector"] or "",
            skills=[s.strip() for s in (r["skills"] or "").split(",") if s.strip()],
            remote=r["remote"] or "",
        )
        jobs.append(job)
    return jobs


def get_latest_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """Get analysis data from the most recent run."""
    from src.analyzer import analyze

    run = conn.execute(
        "SELECT id FROM scrape_runs ORDER BY run_timestamp DESC LIMIT 1"
    ).fetchone()
    if not run:
        return {"total": 0}

    jobs = get_jobs_for_run(conn, run["id"])
    return analyze(jobs)


def get_trend_data(conn: sqlite3.Connection) -> dict[str, Any]:
    """Aggregate data across all runs for time-series charts."""
    runs = conn.execute(
        "SELECT id, run_date, total_jobs FROM scrape_runs ORDER BY run_timestamp ASC"
    ).fetchall()

    if not runs:
        return {"dates": [], "skills": {}, "categories": {}, "remote": {}, "totalPerRun": []}

    dates = []
    total_per_run = []
    described_per_run: list[int] = []
    skills_over_time: dict[str, list[int]] = {}
    skills_pct_over_time: dict[str, list[float]] = {}
    categories_over_time: dict[str, list[int]] = {}
    remote_over_time: dict[str, list[int]] = {}

    all_skills: set[str] = set()
    all_categories: set[str] = set()
    all_remote: set[str] = set()

    # First pass: collect all unique values
    for run in runs:
        rows = conn.execute(
            "SELECT skills, category, remote FROM jobs WHERE run_id = ?", (run["id"],)
        ).fetchall()
        for row in rows:
            if row["skills"]:
                for s in row["skills"].split(", "):
                    if s.strip():
                        all_skills.add(s.strip())
            if row["category"]:
                all_categories.add(row["category"])
            if row["remote"]:
                all_remote.add(row["remote"])

    # Second pass: count per run
    for run in runs:
        dates.append(run["run_date"])
        total_per_run.append(run["total_jobs"])

        rows = conn.execute(
            "SELECT skills, category, remote, "
            "(TRIM(COALESCE(description,'')) != '') AS has_text FROM jobs WHERE run_id = ?",
            (run["id"],)
        ).fetchall()
        described = sum(1 for r in rows if r["has_text"])
        described_per_run.append(described)

        # Count skills
        skill_counts: dict[str, int] = {s: 0 for s in all_skills}
        cat_counts: dict[str, int] = {c: 0 for c in all_categories}
        remote_counts: dict[str, int] = {r: 0 for r in all_remote}

        for row in rows:
            if row["skills"]:
                for s in row["skills"].split(", "):
                    s = s.strip()
                    if s in skill_counts:
                        skill_counts[s] += 1
            if row["category"] and row["category"] in cat_counts:
                cat_counts[row["category"]] += 1
            if row["remote"] and row["remote"] in remote_counts:
                remote_counts[row["remote"]] += 1

        for s in all_skills:
            skills_over_time.setdefault(s, []).append(skill_counts[s])
            # A run with too little retrieved text cannot carry a share; the
            # early runs had none at all. None leaves a gap in the line instead
            # of a fake zero that the chart would draw as a cliff.
            skills_pct_over_time.setdefault(s, []).append(
                round(100.0 * skill_counts[s] / described, 1) if described >= 30 else None
            )
        for c in all_categories:
            categories_over_time.setdefault(c, []).append(cat_counts[c])
        for r in all_remote:
            remote_over_time.setdefault(r, []).append(remote_counts[r])

    # Keep only top 8 skills by total count
    skill_totals = {s: sum(v) for s, v in skills_over_time.items()}
    top_skills = sorted(skill_totals, key=skill_totals.get, reverse=True)[:8]
    skills_over_time = {s: skills_over_time[s] for s in top_skills}
    skills_pct_over_time = {s: skills_pct_over_time[s] for s in top_skills}

    return {
        "skillsPct": skills_pct_over_time,
        "describedPerRun": described_per_run,
        "dates": dates,
        "skills": skills_over_time,
        "categories": categories_over_time,
        "remote": remote_over_time,
        "totalPerRun": total_per_run,
    }


TITLE_LEVELS = ("junior", "intern", "mid", "senior", "lead", "head")


def get_seniority_by_month(conn: sqlite3.Connection) -> dict[str, Any]:
    """Level in the title of each distinct ad, by the month it was first seen.

    An ad is counted once, in its first month, so a long-lived ad does not
    weigh more than a short one. The level is read from the title only (see
    classify_title_level); "unknown" ads stay in newAds but not in stated.
    """
    from src.classifier import classify_title_level

    rows = conn.execute(
        "SELECT j.url, MIN(r.run_date) AS first_seen, "
        "(SELECT title FROM jobs WHERE url = j.url ORDER BY run_id LIMIT 1) AS title "
        "FROM jobs j JOIN scrape_runs r ON r.id = j.run_id "
        "WHERE j.url IS NOT NULL AND j.url != '' "
        "GROUP BY j.url ORDER BY first_seen"
    ).fetchall()

    months: list[str] = []
    counts: dict[str, dict[str, int]] = {}
    for row in rows:
        month = str(row["first_seen"])[:7]
        if month not in counts:
            months.append(month)
            counts[month] = {lvl: 0 for lvl in TITLE_LEVELS}
            counts[month]["unknown"] = 0
        counts[month][classify_title_level(row["title"] or "")] += 1

    return {
        "months": months,
        "newAds": [sum(counts[m].values()) for m in months],
        "stated": [sum(counts[m][lvl] for lvl in TITLE_LEVELS) for m in months],
        "levels": {lvl: [counts[m][lvl] for m in months] for lvl in TITLE_LEVELS},
    }


def get_dashboard_data(db_path: str = "data/jobs.db") -> dict[str, Any]:
    """Get all data needed for the dashboard in a single call."""
    conn = init_db(db_path)

    runs = get_all_runs(conn)
    snapshot = get_latest_snapshot(conn)
    trends = get_trend_data(conn)
    seniority_by_month = get_seniority_by_month(conn)

    # Aggregate top companies across all runs. A posting is re-observed every
    # day it stays open, so COUNT(*) ranks how long ads stay up rather than how
    # many roles a company posts. Rank on distinct URLs; keep the row count as
    # "observations" for anyone who needs the old number.
    company_rows = conn.execute(
        "SELECT company, COUNT(DISTINCT url) AS postings, COUNT(*) AS observations "
        "FROM jobs WHERE company != '' AND url IS NOT NULL AND url != '' "
        "GROUP BY company ORDER BY postings DESC, observations DESC"
    ).fetchall()
    ranked = [
        {
            "name": r["company"],
            "count": r["postings"],
            "observations": r["observations"],
            "intermediary": _is_intermediary(r["company"]),
        }
        for r in company_rows
    ]
    top_companies = ranked[:10]
    top_employers = [c for c in ranked if not c["intermediary"]][:10]

    # One row is one posting seen on one day, so COUNT(*) counts scraping
    # effort, not jobs. The headline must be distinct postings; the row count
    # is kept as "observations" because it is what the trends are built from.
    total_observations = conn.execute("SELECT COUNT(*) as cnt FROM jobs").fetchone()["cnt"]
    total_postings = conn.execute(
        "SELECT COUNT(DISTINCT url) as cnt FROM jobs WHERE url IS NOT NULL AND url != ''"
    ).fetchone()["cnt"]

    conn.close()

    return {
        "lastUpdated": runs[0]["run_date"] if runs else "",
        "totalJobsTracked": total_postings,
        "totalObservations": total_observations,
        "totalRuns": len(runs),
        "latestSnapshot": _serialise_snapshot(snapshot),
        "trends": trends,
        "seniorityByMonth": seniority_by_month,
        "topCompanies": top_companies,
        "topEmployers": top_employers,
    }


# Staffing agencies, talent marketplaces and job boards post on behalf of
# employers, often under a placeholder name ("Uitzendbureau" is Dutch for
# "staffing agency"). Matching is by name fragment, so it is a floor: an
# unlisted agency still shows up as an employer until it is added here.
_INTERMEDIARY_MARKERS = (
    "uitzendbureau", "recruit", "staffing", "detachering", "werving",
    "studentjob", "jobgether", "harnham", "turing", "synsel", "jouwtechniekbaan",
)


def _is_intermediary(company: str) -> bool:
    name = company.lower()
    return any(marker in name for marker in _INTERMEDIARY_MARKERS)


def _serialise_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Convert analyzer tuples to JSON-friendly dicts."""
    out: dict[str, Any] = {"total": snapshot.get("total", 0)}
    for key in ("by_category", "by_seniority", "by_remote", "by_sector",
                "by_source", "by_location", "top_skills", "top_companies"):
        value = snapshot.get(key, [])
        if isinstance(value, list) and value and isinstance(value[0], tuple):
            out[key] = [{"name": v[0], "count": v[1], "pct": v[2]} for v in value]
        else:
            out[key] = value
    return out
