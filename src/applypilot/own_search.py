"""Your own job search with the steps of a client's: LinkedIn, Indeed and employers' career sites, free rules
before the AI, checked links, an Excel list, and you apply yourself with your own resume.

`applypilot my setup` adds a `client:` block to the searches.yaml of your data folder. The keywords, places and
scoring rules already there stay as they are; none of a client's own criteria (employers, salary, years) is used."""

import json
from datetime import datetime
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
    backup = Path(folder) / "backups" / f"searches_{datetime.now():%Y%m%d_%H%M%S}.yaml"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text(text, encoding="utf-8")
    path.write_text(text.rstrip("\n") + "\n" + added, encoding="utf-8")
    return {"block": block, "backup": backup, "new": True}
