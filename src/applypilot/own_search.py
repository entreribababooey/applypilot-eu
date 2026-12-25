"""Your own job search with the steps of a client's: LinkedIn, Indeed and employers' career sites, free rules
before the AI, checked links, an Excel list, and you apply yourself with your own resume.

`applypilot my setup` adds a `client:` block to the searches.yaml of your data folder. The keywords, places and
scoring rules already there stay as they are; none of a client's own criteria (employers, salary, years) is used."""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from applypilot.client import _fold, detect_country

EMPLOYERS = "global500_euronext100"          # whose career sites are searched; other employers stay welcome
# Typed on a career site, and what a title there must hold. Sites allow few requests, so two wide searches.
MARKETING_SEARCHES = ["marketing", "crm"]
MARKETING_TITLES = ["marketing", "webmarketing", "crm", "martech", "marketo", "growth", "campaign", "campaigns",
                    "campagnes", "emailing", "lead generation", "demand generation", "customer data"]


class OwnSetupError(ValueError):
    pass


def block_for(cfg: dict, profile: dict) -> dict:
    """The `client:` block for a searches.yaml and profile.json of someone looking for a job of his own."""
    places = [x if isinstance(x, dict) else {"location": str(x)} for x in cfg.get("locations") or []]
    countries = [detect_country(p.get("location")) or detect_country(p.get("country_indeed")) for p in places]
    countries = list(dict.fromkeys(c for c in countries if c))
    if not cfg.get("queries") or not countries:
        raise OwnSetupError("searches.yaml has no keywords or no places yet")
    cities = [str(p.get("location") or "").split(",")[0].strip() for p in places if not p.get("remote")]
    block = {"company_preset": EMPLOYERS, "companies_only": False, "exclude_agencies": False,
             "countries": countries, "locations": list(dict.fromkeys(c for c in cities if c)),
             "priority": ["fit", "location"]}
    words = {w for q in cfg["queries"] for w in _fold(q["query"] if isinstance(q, dict) else q).split()}
    if words & {"marketing", "crm"}:
        block.update(site_searches=MARKETING_SEARCHES, site_titles=MARKETING_TITLES)

    from applypilot.scoring.scorer import _parse_years
    scoring = profile.get("scoring") or {}
    years = _parse_years((profile.get("experience") or {}).get("years_of_experience_total"))
    if years is not None:
        # the scoring caps a posting from this many years on: no need to pay for reading it
        cap = int(scoring.get("max_years_cap", years + int(scoring.get("max_extra_years_before_cap", 5))))
        block["experience_years"] = [0, cap - 1]
        if years <= 2:
            block["level"] = "junior"
    return block


def set_up(folder: Path) -> dict:
    """Write the block, keeping the file's own text and a copy of the old version. Returns {block, backup, new}."""
    path = Path(folder) / "searches.yaml"
    try:
        text = path.read_text(encoding="utf-8")
        profile = json.loads((Path(folder) / "profile.json").read_text(encoding="utf-8"))
        cfg = yaml.safe_load(text) or {}
    except (OSError, ValueError, yaml.YAMLError) as e:
        raise OwnSetupError(f"cannot read the settings in {folder}: {e}") from e
    if cfg.get("client"):
        return {"block": cfg["client"], "backup": None, "new": False}
    block = block_for(cfg, profile)
    added = ("\n# Same steps as for a client (written by `applypilot my setup`; delete this block to go back)\n"
             + yaml.safe_dump({"client": block}, allow_unicode=True, sort_keys=False, width=110))
    if yaml.safe_load(text.rstrip("\n") + "\n" + added) != {**cfg, "client": block}:
        raise OwnSetupError("searches.yaml has an unusual form, the block cannot be added safely")
    backup = _back_up(folder, "searches.yaml")
    path.write_text(text.rstrip("\n") + "\n" + added, encoding="utf-8")
    return {"block": block, "backup": backup, "new": True}


def _back_up(folder: Path, name: str) -> Path:
    source = Path(folder) / name
    backup = Path(folder) / "backups" / f"{source.stem}_{datetime.now():%Y%m%d_%H%M%S_%f}{source.suffix}"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    return backup


def change_rules(folder: Path, country: str = "", salary: str = "", min_employees: int | None = None) -> dict:
    """Your own limits: a whole country, a pay range in EUR gross a year, a company size. Returns the block."""
    from applypilot.client_setup import ClientSetupError, jobspy_location, parse_locations
    path, profile_path = Path(folder) / "searches.yaml", Path(folder) / "profile.json"
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    block = cfg["client"]
    if country:
        try:
            wanted = parse_locations(country)
        except ClientSetupError as e:
            raise OwnSetupError(str(e)) from e
        if any(w["city"] for w in wanted):
            raise OwnSetupError(f"not a country: {country}")
        names = [w["country"] for w in wanted]
        # A job board answers with its first results only: the cities searched so far stay, next to the whole country
        cities = [p for p in cfg.get("locations") or [] if isinstance(p, dict) and not p.get("remote")
                  and not p.get("whole_country") and detect_country(p.get("location")) in names]
        cfg["locations"] = [jobspy_location(w) for w in wanted] + cities
        block.update(countries=names, locations=[], priority=["fit", "salary"])
        profile.setdefault("scoring", {})["location_note"] = (
            f"Any place in {' or '.join(names)} is equally good: no city counts in favour or against, "
            "whatever is said above.")
    if salary:
        amounts = [int(x) * (1000 if int(x) < 1000 else 1) for x in re.findall(r"\d+", re.sub(r"(?<=\d)[ .,](?=\d{3})", "", salary))]
        if len(amounts) not in (1, 2) or amounts != sorted(amounts):
            raise OwnSetupError(f"--salary must look like 42000-55000, not {salary}")
        block.update(salary_min=amounts[0], salary_max=amounts[-1], salary_hard_filter=True, salary_in_text=True)
        profile.setdefault("compensation", {}).update(salary_range_min=str(amounts[0]), salary_range_max=str(amounts[-1]))
    if min_employees is not None:
        block["min_employees"] = int(min_employees)
    _back_up(folder, "searches.yaml")
    _back_up(folder, "profile.json")
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, width=110), encoding="utf-8")
    profile_path.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return block


def judge_again(conn, min_score: int = 6) -> dict:
    """After a change: apply the rules to the postings already there. Those on the list whose company size nobody
    noted go back to the AI, which gives it with the score."""
    from applypilot.client import EXCLUDED_PREFIX, build_company_index, client_companies, client_settings, match_company
    from applypilot.client import reopen_postings
    listed = ("SELECT url, company FROM jobs WHERE fit_score >= ? AND apply_status IS NULL "
              "AND COALESCE(score_reasoning, '') NOT LIKE ?")
    args = (min_score, EXCLUDED_PREFIX + "%")
    before = len(conn.execute(listed, args).fetchall())
    reopen_postings(conn)
    after = conn.execute(listed, args).fetchall()
    settings = client_settings() or {}
    again = []
    if settings.get("min_employees"):
        index = build_company_index(client_companies(settings))
        again = [r["url"] for r in conn.execute(listed + " AND COALESCE(company_employees, '') = ''", args)
                 if not match_company(r["company"], index)]
        conn.executemany("UPDATE jobs SET fit_score = NULL, score_reasoning = NULL, scored_at = NULL WHERE url = ?",
                         [(u,) for u in again])
        conn.commit()
    return {"out": before - len(after), "again": len(again)}


def retry_failed(conn, days: int = 3) -> int:
    """Postings the AI could not score lately (no credit left, no connection) are scored in the next run."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    n = conn.execute("UPDATE jobs SET fit_score = NULL, score_reasoning = NULL, scored_at = NULL WHERE fit_score = 0 "
                     "AND score_reasoning LIKE '%LLM error:%' AND scored_at >= ?", (since,)).rowcount
    conn.commit()
    return n
