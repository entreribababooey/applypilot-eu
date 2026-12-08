"""Add a single job posting by hand (JobTeaser, referrals, any page the crawlers cannot reach).

    applypilot add <url>                          # the enrich stage fetches the page later
    pbpaste | applypilot add <url> --stdin        # macOS: description copied from the browser
    applypilot add <url> --file offer.txt --title "Chargé CRM" --company ACME --score

A row added with a description is stored as already enriched, so it goes straight to
scoring; without one, the enrich stage tries to read the page (pages behind a login,
such as a school JobTeaser, need the description pasted in).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from applypilot.database import get_connection

# Known boards -> the `site` label used everywhere else (dashboard, how_heard answer)
_SITE_NAMES = {
    "jobteaser": "jobteaser",
    "linkedin": "linkedin",
    "indeed": "indeed",
    "welcometothejungle": "WelcomeToTheJungle",
    "apec": "apec",
    "francetravail": "francetravail",
    "hellowork": "hellowork",
    "glassdoor": "glassdoor",
    "myworkdayjobs": "workday",
    "smartrecruiters": "smartrecruiters",
    "greenhouse": "greenhouse",
    "lever": "lever",
    "teamtailor": "teamtailor",
}
_TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|trk|ref$|refId$|trackingId$|src$|from$)", re.I)
MIN_DESCRIPTION_CHARS = 200


class ManualAddError(ValueError):
    pass


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise ManualAddError(f"not a web address: {url!r} (it must start with http:// or https://)")
    parts = urlsplit(url)
    if not parts.netloc:
        raise ManualAddError(f"not a web address: {url!r}")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING.match(k)]
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, urlencode(query), ""))


def site_from_url(url: str) -> str:
    host = urlsplit(url).netloc.lower().split(":")[0]
    labels = [p for p in host.split(".") if p not in ("www", "fr", "jobs", "careers", "career", "emploi", "boards")]
    for label in labels:
        for key, name in _SITE_NAMES.items():
            if key in label:
                return name
    # Unknown host: the registrable name (careers.acme.com -> acme)
    core = [p for p in host.split(".") if p != "www"]
    return core[-2] if len(core) >= 2 else host


def add_job(url: str, title: str | None = None, company: str | None = None,
            location: str | None = None, description: str | None = None, conn=None) -> dict:
    """Insert (or complete) one job. Returns {"status": "added"|"updated"|"exists", "url", "site", "enriched"}."""
    url = normalize_url(url)
    site = site_from_url(url)
    desc = (description or "").strip()
    if desc and len(desc) < MIN_DESCRIPTION_CHARS:
        raise ManualAddError(
            f"the description is only {len(desc)} characters; paste the full posting "
            f"(at least {MIN_DESCRIPTION_CHARS}) or leave it out and let the enrich stage fetch the page"
        )
    full = None
    if desc:
        header = [f"Entreprise : {company}" if company else "", f"Lieu : {location}" if location else ""]
        full = "\n".join(h for h in header if h)
        full = f"{full}\n\n{desc}".strip() if full else desc
    conn = conn or get_connection()
    now = datetime.now(timezone.utc).isoformat()

    row = conn.execute("SELECT title, full_description FROM jobs WHERE url = ?", (url,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO jobs (url, title, description, location, site, company, strategy, discovered_at, "
            "full_description, application_url, detail_scraped_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (url, (title or "").strip() or None, desc[:500] or None, (location or "").strip() or None,
             site, (company or "").strip() or None, "manual", now, full, url if full else None,
             now if full else None),
        )
        conn.commit()
        return {"status": "added", "url": url, "site": site, "enriched": bool(full)}

    if full and not row[1]:
        conn.execute(
            "UPDATE jobs SET full_description = ?, application_url = coalesce(application_url, ?), "
            "detail_scraped_at = ?, detail_error = NULL, title = coalesce(title, ?) WHERE url = ?",
            (full, url, now, (title or "").strip() or None, url),
        )
        conn.commit()
        return {"status": "updated", "url": url, "site": site, "enriched": True}
    return {"status": "exists", "url": url, "site": site, "enriched": bool(row[1])}


def score_one(url: str, conn=None, scorer=None) -> dict:
    """Score a single stored job now. Returns the scorer result; a model error (score 0) is not saved."""
    from applypilot.config import RESUME_PATH
    conn = conn or get_connection()
    row = conn.execute("SELECT * FROM jobs WHERE url = ?", (url,)).fetchone()
    if row is None:
        raise ManualAddError(f"no job with url {url}")
    job = dict(row)
    if not job.get("full_description"):
        raise ManualAddError("this job has no description yet: run `applypilot run enrich` or add one with --stdin/--file")
    job["title"] = job.get("title") or "(title not given)"
    if scorer is None:
        from applypilot.scoring.scorer import score_job as scorer
    result = scorer(RESUME_PATH.read_text(encoding="utf-8"), job)
    if result.get("score", 0) > 0:
        conn.execute(
            "UPDATE jobs SET fit_score = ?, score_reasoning = ?, scored_at = ? WHERE url = ?",
            (result["score"], f"{result.get('keywords', '')}\n{result.get('reasoning', '')}",
             datetime.now(timezone.utc).isoformat(), url),
        )
        conn.commit()
    return result
