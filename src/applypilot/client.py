"""Client mode: apply for someone else with their own resume and their own rules.

A client lives in his own data folder (APPLYPILOT_DIR), created by `applypilot client new`
or the dashboard's "Clients" page. Two files drive this mode:

profile.json
    "resume_mode": "fixed"      -> every application uses the client's original PDF
                                   (resume_fixed.pdf), never an AI-edited version, and no
                                   AI cover letter is written.

searches.yaml
    client:
      companies:                  # only these companies are applied to (companies_only)
        - {name: "TotalEnergies", rank: 21, aliases: ["Total"]}
        - {name: "AXA", rank: 46}
      companies_only: true
      locations: ["Paris", "Lyon", "Germany"]      # earlier = higher priority
      salary_min: 45000            # EUR gross per year
      salary_max: 60000
      salary_hard_filter: true     # a posted maximum below salary_min is never applied to

Rules, applied before any LLM call so excluded postings cost nothing:
  * company not on the list               -> excluded (companies_only)
  * posted salary entirely below the floor -> excluded (salary_hard_filter)
  * postings without a salary are kept.
Excluded postings get fit_score 1 and a reasoning that starts with "EXCLUDED (client rules)",
so no later stage picks them up and the dashboard shows why.

Priority (the order the apply queue follows): company rank (Fortune Global 500 rank from the
client's list) > location (order of `locations`) > salary (in range, unknown, below) > fit score.
"""

from __future__ import annotations

import logging
import re
import shutil
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from applypilot import config
from applypilot.database import get_connection

log = logging.getLogger(__name__)

EXCLUDED_PREFIX = "EXCLUDED (client rules)"
FIXED_PDF = "resume_fixed.pdf"
FIXED_TXT = "resume_fixed.txt"
UNLISTED_RANK = 999
UNKNOWN_LOCATION = 99
HOURS_PER_YEAR = 1607          # French legal working year
_SUFFIXES = {
    "sa", "sas", "sasu", "se", "sarl", "snc", "group", "groupe", "france", "inc", "incorporated", "ltd",
    "limited", "plc", "ag", "gmbh", "holding", "holdings", "corp", "corporation", "company", "co", "the",
    "international", "nv", "bv", "spa", "srl", "llc", "et", "cie",
}


# ── settings ─────────────────────────────────────────────────────────────────

def client_settings(cfg: dict | None = None) -> dict | None:
    """The `client:` block of searches.yaml, or None when this folder is not a client."""
    cfg = cfg if cfg is not None else (config.load_search_config() or {})
    block = cfg.get("client")
    return block if isinstance(block, dict) and block else None


def fixed_resume_mode(profile: dict | None = None) -> bool:
    try:
        profile = profile if profile is not None else config.load_profile()
    except Exception:
        return False
    return str((profile or {}).get("resume_mode", "")).lower() == "fixed"


def search_queries(cfg: dict) -> list[dict]:
    """Queries to search. With a company-only client, search each listed company by name
    (keywords are not used for searching: they would pull in the whole market, which the
    company rule then throws away). Otherwise the queries of searches.yaml."""
    settings = client_settings(cfg)
    if settings and settings.get("companies_only", True) and settings.get("companies") \
            and settings.get("search_by", "company") == "company":
        out, seen = [], set()
        for item in settings["companies"]:
            name = (item.get("name") if isinstance(item, dict) else str(item)) or ""
            if name.strip() and name.strip().lower() not in seen:
                seen.add(name.strip().lower())
                out.append({"query": name.strip(), "tier": 1})
        return out
    return list(cfg.get("queries") or [])


# City / region -> France Travail département codes
_DEPTS = {
    "paris": ["75", "92", "93", "94"], "ile de france": ["75", "77", "78", "91", "92", "93", "94", "95"],
    "la defense": ["92"], "lyon": ["69"], "marseille": ["13"], "toulouse": ["31"], "nice": ["06"],
    "nantes": ["44"], "strasbourg": ["67"], "montpellier": ["34"], "bordeaux": ["33"], "lille": ["59"],
    "rennes": ["35"], "grenoble": ["38"], "aix en provence": ["13"], "sophia antipolis": ["06"],
}


def francetravail_departements(cfg: dict) -> list[str] | None | bool:
    """Départements for a client's French cities; [] = the whole of France; None = not a client;
    False = the client has no location in France (France Travail is skipped)."""
    settings = client_settings(cfg)
    if not settings:
        return None
    from applypilot.client_setup import _fold
    depts: list[str] = []
    in_france = False
    for loc in cfg.get("locations") or []:
        label = loc.get("location", "") if isinstance(loc, dict) else str(loc)
        if (loc.get("country_indeed") if isinstance(loc, dict) else "france") != "france":
            continue
        in_france = True
        city = _fold(label.split(",")[0])
        if city in ("france", ""):
            return []                           # a France-wide location: no département filter
        for d in _DEPTS.get(city, []):
            if d not in depts:
                depts.append(d)
    return depts if in_france else False


# ── company matching ─────────────────────────────────────────────────────────

def normalize_company(name: str | None) -> str:
    if not name:
        return ""
    text = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    words = [w for w in text.split() if w not in _SUFFIXES]
    return " ".join(words)


def build_company_index(companies: list) -> list[tuple[str, int, str]]:
    """[(normalized alias, rank, canonical name)], longest alias first."""
    index: list[tuple[str, int, str]] = []
    for i, item in enumerate(companies or []):
        if isinstance(item, str):
            item = {"name": item}
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        try:
            rank = int(item.get("rank")) if item.get("rank") not in (None, "") else 500 + i
        except (TypeError, ValueError):
            rank = 500 + i
        for alias in [name, *(item.get("aliases") or [])]:
            norm = normalize_company(alias)
            if norm:
                index.append((norm, rank, name))
    index.sort(key=lambda t: -len(t[0]))
    return index


def match_company(company: str | None, index: list[tuple[str, int, str]]) -> tuple[int, str] | None:
    """(rank, canonical name) when the posting's company is on the list."""
    norm = normalize_company(company)
    if not norm:
        return None
    padded = f" {norm} "
    compact = norm.replace(" ", "")
    for alias, rank, name in index:
        if norm == alias or f" {alias} " in padded or (len(norm) >= 4 and f" {norm} " in f" {alias} "):
            return rank, name
        a_compact = alias.replace(" ", "")
        words = norm.split()
        prefixes = {"".join(words[:k]) for k in range(1, len(words) + 1)}
        if compact == a_compact or a_compact in prefixes:
            return rank, name   # "LOREAL Paris" vs "L'Oréal", "Total Energies" vs "TotalEnergies"
    return None


# ── salary ───────────────────────────────────────────────────────────────────

_NUM = re.compile(r"(\d{1,3}(?:[   .,]\d{3})+|\d+(?:[.,]\d+)?)\s*(k|K)?")


def parse_salary(text: str | None) -> tuple[float, float] | None:
    """(low, high) in yearly gross units from a free-text salary; None when unknown."""
    if not text:
        return None
    t = str(text)
    low = t.lower()
    values: list[float] = []
    used_k = False
    for raw, k in _NUM.findall(t):
        digits = re.sub(r"[   ]", "", raw)
        if re.fullmatch(r"\d{1,3}([.,]\d{3})+", digits):
            digits = re.sub(r"[.,]", "", digits)
        else:
            digits = digits.replace(",", ".")
        try:
            v = float(digits)
        except ValueError:
            continue
        if k:
            v *= 1000
            used_k = True
        values.append(v)
    if used_k:                           # "45-55k": the k applies to the whole range
        values = [v * 1000 if v < 1000 else v for v in values]
    values = [v for v in values if v >= 5]
    if not values:
        return None
    lo, hi = min(values), max(values)
    if re.search(r"/\s*h|hour|heure|horaire|/hr", low):
        factor = HOURS_PER_YEAR
    elif re.search(r"month|mois|mensuel|monthly|/mo\b", low):
        factor = 12
    elif re.search(r"day|jour|daily", low):
        factor = 218
    elif hi < 1000:                      # "45-55" with no unit: thousands per year
        factor = 1000
    elif hi < 10000 and not re.search(r"year|an\b|annuel|annual|/yr", low):
        factor = 12                      # "2 500 €" alone is a monthly wage in France
    else:
        factor = 1
    return lo * factor, hi * factor


# ── filters and priority ─────────────────────────────────────────────────────

def _location_index(location: str | None, locations: list[str]) -> int:
    loc = normalize_company(location)  # same accent/punctuation folding
    for i, wanted in enumerate(locations or []):
        w = normalize_company(wanted)
        if w and f" {w} " in f" {loc} ":
            return i
    return UNKNOWN_LOCATION


def _salary_bucket(salary: str | None, settings: dict) -> int:
    parsed = parse_salary(salary)
    floor = settings.get("salary_min")
    if parsed is None or not floor:
        return 1
    return 0 if parsed[1] >= float(floor) else 2


def apply_client_filters(conn=None, cfg: dict | None = None) -> dict:
    """Exclude postings that break the client's rules (before scoring). Returns counts."""
    settings = client_settings(cfg)
    stats = {"checked": 0, "excluded_company": 0, "excluded_salary": 0}
    if not settings:
        return stats
    conn = conn or get_connection()
    index = build_company_index(settings.get("companies") or [])
    companies_only = settings.get("companies_only", True) and bool(index)
    floor = settings.get("salary_min")
    hard = bool(settings.get("salary_hard_filter", True)) and bool(floor)
    now = datetime.now(timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT url, company, site, strategy, salary FROM jobs "
        "WHERE apply_status IS NULL AND (score_reasoning IS NULL OR score_reasoning NOT LIKE ?)",
        (EXCLUDED_PREFIX + "%",),
    ).fetchall()
    for r in rows:
        stats["checked"] += 1
        company = r["company"] or (r["site"] if r["strategy"] == "workday_api" else None)
        reason = None
        if companies_only and match_company(company, index) is None:
            reason = f"company not on the client's list ({company or 'unknown company'})"
            stats["excluded_company"] += 1
        elif hard:
            parsed = parse_salary(r["salary"])
            if parsed and parsed[1] < float(floor):
                reason = f"posted salary {r['salary']} is below the client's minimum {int(float(floor))}"
                stats["excluded_salary"] += 1
        if reason:
            conn.execute(
                "UPDATE jobs SET fit_score = 1, score_reasoning = ?, scored_at = ?, priority_rank = NULL "
                "WHERE url = ?",
                (f"{EXCLUDED_PREFIX}: {reason}", now, r["url"]),
            )
    conn.commit()
    if stats["excluded_company"] or stats["excluded_salary"]:
        log.info("Client rules: %d checked, %d excluded (company), %d excluded (salary)",
                 stats["checked"], stats["excluded_company"], stats["excluded_salary"])
    return stats


def compute_priority(conn=None, cfg: dict | None = None) -> int:
    """Write jobs.priority_rank (lower = apply first). Returns the number of ranked jobs."""
    settings = client_settings(cfg)
    if not settings:
        return 0
    conn = conn or get_connection()
    index = build_company_index(settings.get("companies") or [])
    locations = [str(x) for x in settings.get("locations") or []]
    rows = conn.execute(
        "SELECT url, company, site, strategy, salary, location, fit_score, application_url FROM jobs "
        "WHERE apply_status IS NULL AND (score_reasoning IS NULL OR score_reasoning NOT LIKE ?)",
        (EXCLUDED_PREFIX + "%",),
    ).fetchall()
    for r in rows:
        company = r["company"] or (r["site"] if r["strategy"] == "workday_api" else None)
        m = match_company(company, index)
        rank = min(m[0], UNLISTED_RANK) if m else UNLISTED_RANK
        fit = r["fit_score"] if r["fit_score"] is not None else 0
        key = (rank * 1_000_000 + min(_location_index(r["location"], locations), 99) * 10_000
               + _salary_bucket(r["salary"], settings) * 100 + (10 - max(0, min(10, fit))))
        if needs_board_account(r["url"], r["application_url"]):
            key += BOARD_ONLY_PENALTY
        conn.execute("UPDATE jobs SET priority_rank = ? WHERE url = ?", (key, r["url"]))
    conn.commit()
    return len(rows)


BOARD_ONLY_PENALTY = 10_000_000_000      # after every directly applicable posting
_BOARDS = ("linkedin.com",)


def needs_board_account(url: str | None, application_url: str | None) -> bool:
    """A job-board posting with no direct link to the employer's site (e.g. LinkedIn Easy Apply)."""
    on_board = any(b in (url or "").lower() for b in _BOARDS)
    direct = (application_url or "").lower()
    return on_board and (not direct.startswith("http") or any(b in direct for b in _BOARDS))


def explain_priority(rank: int | None) -> str:
    if rank is None:
        return "-"
    board = rank >= BOARD_ONLY_PENALTY
    rank = rank % BOARD_ONLY_PENALTY
    company, rest = divmod(rank, 1_000_000)
    loc, rest = divmod(rest, 10_000)
    sal, fit = divmod(rest, 100)
    return (f"company rank {company if company < UNLISTED_RANK else 'unlisted'} · "
            f"location #{loc + 1 if loc < UNKNOWN_LOCATION else '?'} · "
            f"salary {['in range', 'not posted', 'below'][sal] if sal < 3 else '?'} · fit {10 - fit}"
            + (" · LinkedIn only (last; agent looks for the company site)" if board else ""))


# ── fixed resume ─────────────────────────────────────────────────────────────

def fixed_resume_paths() -> tuple[Path, Path]:
    return config.APP_DIR / FIXED_PDF, config.APP_DIR / FIXED_TXT


def run_fixed_tailoring(min_score: int = 7, conn=None) -> dict:
    """Fixed-resume mode: link every eligible job to the client's own PDF; no LLM involved."""
    pdf, txt = fixed_resume_paths()
    if not pdf.exists():
        raise FileNotFoundError(f"Fixed-resume mode: {pdf} is missing (the client's original PDF).")
    if not txt.exists():
        src = config.RESUME_PATH
        if src.exists():
            shutil.copy(src, txt)
        else:
            txt.write_text("", encoding="utf-8")
    conn = conn or get_connection()
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "UPDATE jobs SET tailored_resume_path = ?, tailored_at = ? "
        "WHERE fit_score >= ? AND tailored_resume_path IS NULL AND full_description IS NOT NULL "
        "AND (score_reasoning IS NULL OR score_reasoning NOT LIKE ?)",
        (str(txt), now, min_score, EXCLUDED_PREFIX + "%"),
    )
    conn.commit()
    log.info("Fixed resume: %d job(s) linked to %s (no AI edits)", cur.rowcount, pdf.name)
    return {"approved": cur.rowcount, "failed": 0, "errors": 0, "elapsed": 0.0, "fixed": True}
