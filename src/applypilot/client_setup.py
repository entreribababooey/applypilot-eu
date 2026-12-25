"""Create a client workspace in one step: resume PDF + company list + locations + salary.

Used by the dashboard's "Clients" page (upload form) and by `applypilot client new`.
Each client gets his own folder (default ~/ApplyPilot-clients/<slug>/) with his own
profile, resume, database, Chrome profile and logs; nothing is shared with the operator's
own job search except the LLM keys copied from the operator's api_keys.env.

The resume is never modified: it is stored as resume_fixed.pdf and profile.json gets
"resume_mode": "fixed". The LLM only reads it, once, to draft the profile and the
search keywords, which the operator can review before the first search.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import secrets
import shutil
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import yaml

log = logging.getLogger(__name__)

CLIENTS_ROOT = Path.home() / "ApplyPilot-clients"
COPIED_KEYS = ("GEMINI_API_KEY", "OPENAI_API_KEY", "LLM_API_KEY", "LLM_MODEL", "LLM_URL",
               "FRANCE_TRAVAIL_CLIENT_ID", "FRANCE_TRAVAIL_CLIENT_SECRET")
MIN_RESUME_CHARS = 300

# Country name (fr/en, folded) -> (JobSpy country_indeed, display name)
COUNTRIES = {
    "france": ("france", "France"), "germany": ("germany", "Germany"), "allemagne": ("germany", "Germany"),
    "deutschland": ("germany", "Germany"), "united kingdom": ("uk", "United Kingdom"), "uk": ("uk", "United Kingdom"),
    "royaume uni": ("uk", "United Kingdom"), "england": ("uk", "United Kingdom"), "switzerland": ("switzerland", "Switzerland"),
    "suisse": ("switzerland", "Switzerland"), "belgium": ("belgium", "Belgium"), "belgique": ("belgium", "Belgium"),
    "netherlands": ("netherlands", "Netherlands"), "pays bas": ("netherlands", "Netherlands"),
    "luxembourg": ("luxembourg", "Luxembourg"), "spain": ("spain", "Spain"), "espagne": ("spain", "Spain"),
    "italy": ("italy", "Italy"), "italie": ("italy", "Italy"), "ireland": ("ireland", "Ireland"),
    "irlande": ("ireland", "Ireland"), "usa": ("usa", "United States"), "united states": ("usa", "United States"),
    "etats unis": ("usa", "United States"), "canada": ("canada", "Canada"), "singapore": ("singapore", "Singapore"),
    "singapour": ("singapore", "Singapore"), "hong kong": ("hong kong", "Hong Kong"), "china": ("china", "China"),
    "chine": ("china", "China"), "japan": ("japan", "Japan"), "japon": ("japan", "Japan"),
    "united arab emirates": ("united arab emirates", "United Arab Emirates"), "uae": ("united arab emirates", "United Arab Emirates"),
    "emirats arabes unis": ("united arab emirates", "United Arab Emirates"), "austria": ("austria", "Austria"),
    "autriche": ("austria", "Austria"), "portugal": ("portugal", "Portugal"), "sweden": ("sweden", "Sweden"),
    "suede": ("sweden", "Sweden"), "denmark": ("denmark", "Denmark"), "danemark": ("denmark", "Denmark"),
    "poland": ("poland", "Poland"), "pologne": ("poland", "Poland"),
    # No Indeed site: searched on LinkedIn only (LINKEDIN_ONLY)
    "iceland": ("iceland", "Iceland"), "islande": ("iceland", "Iceland"),
    "monaco": ("monaco", "Monaco"), "quebec": ("canada", "Canada"), "québec": ("canada", "Canada"), "royaume-uni": ("uk", "United Kingdom"), "great britain": ("uk", "United Kingdom"),
    "grande bretagne": ("uk", "United Kingdom"), "schweiz": ("switzerland", "Switzerland"),
}
LINKEDIN_ONLY = {"iceland", "monaco"}
FRENCH_SPEAKING = {"France", "Belgium", "Switzerland", "Luxembourg", "Monaco", "Canada"}   # Canada: Québec
PRIORITY_PRESETS = {"company": ["company", "location", "salary", "fit"],
                    "country": ["country", "company", "salary", "fit"]}
PARIS_AREA = ["Paris", "Île-de-France", "Ile-de-France", "La Défense", "La Defense", "Hauts-de-Seine", "Puteaux",
              "Courbevoie", "Nanterre", "Boulogne-Billancourt", "Issy-les-Moulineaux", "Levallois-Perret",
              "Neuilly-sur-Seine", "Saint-Denis", "Montrouge"]


class ClientSetupError(ValueError):
    pass


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def slugify(name: str) -> str:
    slug = re.sub(r"\s+", "-", _fold(name)).strip("-")
    if not slug:
        raise ClientSetupError("give the client a name (letters or digits)")
    return slug[:40]


# ── inputs ───────────────────────────────────────────────────────────────────

def extract_resume_text(pdf_bytes: bytes) -> str:
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception as e:
        raise ClientSetupError(f"the resume is not a readable PDF ({e})") from e
    text = re.sub(r"[ \t]+\n", "\n", text).strip()
    if len(text) < MIN_RESUME_CHARS:
        raise ClientSetupError("no text could be read from the resume PDF (scanned image?). "
                               "Ask the client for a PDF exported from Word / Google Docs.")
    return text


_NAME_COLS = ("company", "companies", "name", "entreprise", "societe", "nom", "firm", "employer", "公司", "公司名称")
_RANK_COLS = ("rank", "ranking", "rang", "classement", "fortune", "global 500", "排名")
_ALIAS_COLS = ("aliases", "alias", "autres noms", "other names", "别名")
_EMP_COLS = ("employees", "employes", "effectif", "effectifs", "headcount", "staff", "company size", "taille",
             "nombre de salaries", "salaries", "员工", "员工人数", "员工数", "规模")


def parse_company_list(data: bytes, filename: str) -> list[dict]:
    """Companies from .xlsx/.xls/.csv/.txt: name + Fortune Global 500 rank (+ optional aliases)."""
    name = filename.lower()
    rows: list[list[str]] = []
    if name.endswith((".xlsx", ".xlsm", ".xls")):
        import pandas as pd
        try:
            df = pd.read_excel(io.BytesIO(data), header=None, dtype=str)
        except ImportError as e:
            raise ClientSetupError("reading Excel files needs openpyxl: pip install openpyxl") from e
        rows = [[("" if str(v) == "nan" else str(v)).strip() for v in r] for r in df.values.tolist()]
    else:
        text = data.decode("utf-8-sig", errors="replace")
        dialect = csv.Sniffer().sniff(text[:2000], delimiters=",;\t|") if any(c in text[:2000] for c in ",;\t|") else None
        reader = csv.reader(io.StringIO(text), dialect) if dialect else ([line] for line in text.splitlines())
        rows = [[c.strip() for c in r] for r in reader]
    rows = [r for r in rows if any(c for c in r)]
    if not rows:
        raise ClientSetupError("the company list is empty")

    header = [_fold(c) for c in rows[0]]
    header_raw = [str(c).strip().lower() for c in rows[0]]

    def col(options, skip=()):
        for i, (h, raw) in enumerate(zip(header, header_raw)):
            if i in skip:
                continue
            for o in options:
                fo = _fold(o)
                if (fo and h and (h == fo or fo in h.split() or fo in h)) or (not fo and o in raw):
                    return i
        return None

    rank_i = col(_RANK_COLS)
    alias_i = col(_ALIAS_COLS, skip={rank_i})
    emp_i = col(_EMP_COLS, skip={rank_i, alias_i})
    name_i = col(_NAME_COLS, skip={rank_i, alias_i, emp_i})
    if name_i is None and rank_i is None:
        # no header: "Name" or "Name;rank" / "rank;Name" lines
        data_rows, name_i, rank_i = rows, 0, None
        if len(rows[0]) >= 2:
            if re.fullmatch(r"\d+", rows[0][0] or ""):
                rank_i, name_i = 0, 1
            elif re.fullmatch(r"\d+", rows[0][1] or ""):
                rank_i = 1
    else:
        data_rows = rows[1:]
        if name_i is None:
            name_i = next(i for i in range(len(header)) if i != rank_i)
    companies, seen = [], set()
    for r in data_rows:
        cname = r[name_i].strip() if name_i < len(r) else ""
        if not cname or _fold(cname) in seen:
            continue
        seen.add(_fold(cname))
        item = {"name": cname}
        if rank_i is not None and rank_i < len(r):
            m = re.search(r"\d+", r[rank_i] or "")
            if m:
                item["rank"] = int(m.group())
        if alias_i is not None and alias_i < len(r) and r[alias_i]:
            item["aliases"] = [a.strip() for a in re.split(r"[;,/|]", r[alias_i]) if a.strip()]
        if emp_i is not None and emp_i < len(r) and r[emp_i]:
            from applypilot.client import parse_employees
            size = parse_employees(r[emp_i])
            if size:
                item["employees"] = size[1] if size[1] is not None else size[0]
        companies.append(item)
    if not companies:
        raise ClientSetupError("no company names found in the list")
    return companies


def parse_locations(text: str | list, default_country: str = "France") -> list[dict]:
    """'Paris, France\\nLyon\\nGermany' -> ordered JobSpy locations."""
    items = text if isinstance(text, list) else re.split(r"[\n;]+", text or "")
    out = []
    for raw in items:
        raw = str(raw).strip()
        if not raw:
            continue
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        folded_last = _fold(parts[-1])
        if folded_last in COUNTRIES:
            country_code, country = COUNTRIES[folded_last]
            city = ", ".join(parts[:-1])
        else:
            country_code, country = COUNTRIES.get(_fold(default_country), ("france", "France"))
            city = raw
        label = f"{city}, {country}" if city else country
        out.append({"location": label, "city": city, "country": country, "country_indeed": country_code})
    if not out:
        raise ClientSetupError("give at least one city or country")
    return out


# ── LLM draft of profile + keywords ──────────────────────────────────────────

DRAFT_PROMPT = """Read this resume and return ONLY a JSON object (no markdown) with the keys below. Copy facts exactly as written in the resume; use "" or [] when the resume does not say. Never invent anything.

{
  "full_name": "", "email": "", "phone": "", "linkedin_url": "", "city": "", "country": "",
  "current_title": "", "years_of_experience": 0, "education_level": "",
  "languages": [{"language": "", "level": ""}],
  "skills": {"tools_and_technologies": [], "methods_and_domains": [], "certifications": []},
  "candidate_summary": "one line: who the candidate is, from the resume",
  "target_roles": ["5-8 job titles this person can credibly apply for next, from their real experience"],
  "transferable_roles": ["3-5 adjacent job titles"],
  "keywords": {"en": ["8-12 short job-board search queries in English, 1-4 words, most relevant first"],
               "fr": ["8-12 short job-board search queries in French, same meaning"]}
}
"""


def _json_from_text(text: str) -> dict:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ClientSetupError("the model did not return JSON for the resume draft")
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError as e:
        raise ClientSetupError(f"the model returned invalid JSON for the resume draft ({e})") from e


def draft_from_resume(resume_text: str, llm=None, salary_min: int | None = None) -> dict:
    hint = ""
    if salary_min and salary_min >= 70000:
        hint = (f"\nTARGET LEVEL: the candidate looks for roles paid at least {salary_min:,} EUR gross a year. "
                "target_roles and keywords must be job titles at that level (Director, Head of, VP, Lead...), "
                "never specialist, coordinator, assistant or junior titles, and no tool names alone.\n")
    try:
        if llm is None:
            from applypilot.llm import get_client
            llm = get_client()
        raw = llm.chat([{"role": "user", "content": DRAFT_PROMPT + hint + "\nRESUME:\n" + resume_text[:15000]}],
                       max_tokens=4000, temperature=0.1)
    except ClientSetupError:
        raise
    except Exception as e:  # no key, quota, network: report it instead of a server error
        raise ClientSetupError(f"the AI could not read the resume ({e})") from e
    return _json_from_text(raw)


def keywords_from_draft(draft: dict, languages: list[str], limit: int = 16) -> list[str]:
    kw = draft.get("keywords") or {}
    pools = [list(kw.get(lang) or []) for lang in languages]
    out, seen = [], set()
    for i in range(max((len(p) for p in pools), default=0)):        # interleave languages
        for pool in pools:
            if i < len(pool):
                q = str(pool[i]).strip()
                if q and _fold(q) not in seen and len(q) <= 60:
                    seen.add(_fold(q))
                    out.append(q)
    return out[:limit]


# ── build files ──────────────────────────────────────────────────────────────

def build_profile(draft: dict, facts: dict, salary_min: int | None, salary_max: int | None,
                  countries: list[str]) -> dict:
    f = {k: (str(v).strip() if v is not None else "") for k, v in (facts or {}).items()}

    def pick(key, draft_key=None):
        return f.get(key) or str(draft.get(draft_key or key) or "").strip()

    langs = draft.get("languages") or []
    lang_line = ", ".join(f"{l.get('language')} ({l.get('level')})" if l.get("level") else str(l.get("language"))
                          for l in langs if l.get("language"))
    skills = draft.get("skills") or {}
    city, country = pick("city"), pick("country") or (countries[0] if countries else "")
    return {
        "personal": {
            "full_name": pick("full_name"), "preferred_name": (pick("full_name").split() or [""])[0],
            "email": pick("email"), "password": "", "phone": pick("phone"),
            "address": f.get("address", ""), "city": city, "province_state": "", "country": country,
            "postal_code": f.get("postal_code", ""), "linkedin_url": pick("linkedin_url"),
            "github_url": "", "portfolio_url": "", "website_url": "",
            "current_job_title": pick("current_title"), "salutation": f.get("salutation", ""),
            "gender": f.get("gender", ""), "extra_facts": {},
        },
        "work_authorization": {
            "legally_authorized_to_work": f.get("work_authorization", ""),
            "require_sponsorship": f.get("require_sponsorship", ""),
            "work_permit_type": "", "sponsorship_rule": f.get("sponsorship_rule", ""), "permit_choice_rule": "",
        },
        "availability": {
            "earliest_start_date": f.get("earliest_start_date", ""), "notice_period": f.get("notice_period", ""),
            "relocation": f.get("relocation", ""), "travel": "", "work_arrangement": "",
            "contract_types": [c.strip() for c in (f.get("contract_types") or "CDI, CDD").split(",") if c.strip()],
            "available_for_full_time": "Yes",
            "available_for_contract": "CDD / intérim: yes; freelance / independent: no",
        },
        "compensation": {
            "salary_expectation": str(salary_min or ""), "salary_currency": "EUR",
            "salary_range_min": str(salary_min or ""), "salary_range_max": str(salary_max or salary_min or ""),
            "salary_notes": "", "currency_conversion_note": "Figures are EUR gross per year",
        },
        "experience": {
            "years_of_experience_total": str(draft.get("years_of_experience") or ""),
            "education_level": str(draft.get("education_level") or ""),
            "current_title": pick("current_title"), "target_role": ", ".join(draft.get("target_roles") or [])[:200],
        },
        "resume_mode": "fixed",
        "scoring": {
            "candidate_summary": str(draft.get("candidate_summary") or ""),
            "target_roles": draft.get("target_roles") or [],
            "transferable_roles": draft.get("transferable_roles") or [],
            "accepted_contract_types": ["CDI", "CDD"], "allow_entry_level": True, "allow_internship": False,
            "exclude_management_roles": False,
        },
        "skills_boundary": {
            "tools_and_technologies": skills.get("tools_and_technologies") or [],
            "methods_and_domains": skills.get("methods_and_domains") or [],
            "certifications": skills.get("certifications") or [],
        },
        "screening_answers": {"age_18_plus": f.get("age_18_plus", ""), "criminal_record": "",
                              "background_check_consent": "", "previously_worked_here": ""},
        "eeo_voluntary": {"gender": "Decline to self-identify", "race_ethnicity": "Decline to self-identify",
                          "veteran_status": "Decline to self-identify", "disability_status": "Decline to self-identify"},
        "languages": {"posting_languages": ["English", "French"],
                      "listed": {"en": lang_line, "fr": lang_line} if lang_line else {}},
    }


REQUIRED_FACTS = [
    ("personal.full_name", "full name"), ("personal.email", "email"), ("personal.phone", "phone"),
    ("personal.salutation", "salutation (M. / Mme)"), ("work_authorization.legally_authorized_to_work", "work authorization"),
    ("work_authorization.require_sponsorship", "needs sponsorship?"), ("availability.earliest_start_date", "earliest start date"),
    ("compensation.salary_expectation", "minimum salary"),
]


def missing_facts(profile: dict) -> list[str]:
    out = []
    for path, label in REQUIRED_FACTS:
        node = profile
        for key in path.split("."):
            node = (node or {}).get(key) if isinstance(node, dict) else None
        if not str(node or "").strip():
            out.append(label)
    return out


def new_account_password() -> str:
    """16 characters with upper and lower case, a digit and a symbol, as career sites ask."""
    sets = ("ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnopqrstuvwxyz", "23456789", "!#%*?")
    chars = [secrets.choice(s) for s in sets for _ in range(2)]
    chars += [secrets.choice(sets[0] + sets[1] + sets[2]) for _ in range(8)]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def ensure_account_password(folder: Path) -> bool:
    """Give the client's profile a password for employer career-site accounts when it has none, so that
    accounts are never created with a password nobody knows. Returns True when one was set."""
    path = Path(folder) / "profile.json"
    profile = json.loads(path.read_text(encoding="utf-8"))
    personal = profile.setdefault("personal", {})
    if str(personal.get("password") or "").strip():
        return False
    personal["password"] = new_account_password()
    path.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def jobspy_location(loc: dict) -> dict:
    """searches.yaml `locations` entry for a parsed location."""
    item = {"location": loc["location"], "remote": False, "label": slugify(loc["location"]),
            "country_indeed": loc["country_indeed"], "country": loc["country"]}
    if not loc["city"]:
        item["whole_country"] = True          # keep every result; the country rule checks it later
    if loc["country_indeed"] in LINKEDIN_ONLY:
        item["sites"] = ["linkedin"]          # Indeed has no site there
        item["country_indeed"] = "france"     # unused by LinkedIn; JobSpy wants a known value
    return item


def set_client_locations(folder: Path, locations: str | list) -> dict:
    """Replace a client's locations / countries (order = priority) in searches.yaml and client.json.
    French queries keep searching only the French-speaking countries."""
    import yaml
    path = Path(folder) / "searches.yaml"
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    locs = parse_locations(locations)
    old_fr = {lab for q in cfg.get("queries") or [] for lab in (q.get("markets") or [])}
    cfg["locations"] = [jobspy_location(l) for l in locs]
    cfg.setdefault("defaults", {})["country_indeed"] = cfg["locations"][0]["country_indeed"]
    client = cfg.setdefault("client", {})
    client["locations"] = [l["city"] or l["country"] for l in locs]
    if "countries" in client or "country" in (client.get("priority") or []):
        client["countries"] = list(dict.fromkeys(l["country"] for l in locs))
    fr_markets = [l["label"] for l in cfg["locations"] if l.get("country") in FRENCH_SPEAKING]
    for q in cfg.get("queries") or []:
        if q.get("markets") and old_fr:
            q["markets"] = fr_markets
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    meta_path = Path(folder) / "client.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["locations"] = [l["location"] for l in locs]
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg


CLIENT_KEYS = {"title_words", "min_employees", "accept_recruiters", "recruiter_rank", "experience_years", "salary_min", "salary_max",
               "salary_hard_filter", "exclude_agencies", "agencies", "recruiters", "priority", "company_preset",
               "companies_only", "search_by", "exclude_titles", "fx"}


def set_client_option(folder: Path, key: str, value) -> dict:
    """Set one option of the `client:` block of a client's searches.yaml."""
    import yaml
    if key not in CLIENT_KEYS:
        raise ClientSetupError(f"unknown option {key!r} (known: {', '.join(sorted(CLIENT_KEYS))})")
    path = Path(folder) / "searches.yaml"
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if isinstance(value, str):
        if key == "experience_years":
            nums = [int(x) for x in re.findall(r"\d{1,2}", value)]
            value = [min(nums), max(nums)] if nums else None
        elif key == "title_words":                      # "partnerships, pricing"
            value = [w.strip() for w in value.split(",") if w.strip()]
        else:
            value = yaml.safe_load(value)
    cfg.setdefault("client", {})[key] = value
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return cfg["client"]


def experience_settings(folder: Path) -> tuple:
    """What the client's files say about experience: (range asked of postings, his own years)."""
    import yaml
    from applypilot.client import experience_range
    cfg = yaml.safe_load((Path(folder) / "searches.yaml").read_text(encoding="utf-8")) or {}
    try:
        profile = json.loads((Path(folder) / "profile.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        profile = {}
    return (experience_range(cfg.get("client") or {}),
            str((profile.get("experience") or {}).get("years_of_experience_total") or ""))


def set_client_years(folder: Path, years: int) -> int:
    """The client's total years of experience, in his profile.json (the AI compares postings with it)."""
    path = Path(folder) / "profile.json"
    profile = json.loads(path.read_text(encoding="utf-8"))
    profile.setdefault("experience", {})["years_of_experience_total"] = str(int(years))
    path.write_text(json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8")
    return int(years)


def build_searches(queries: list[str], company_names: list[str], locations: list[dict], companies: list[dict],
                   salary_min: int | None, salary_max: int | None, company_preset: str | None = None,
                   priority: list[str] | None = None, accept_recruiters: bool = False) -> dict:
    """searches.yaml for a client. With a built-in company list or a country-first priority,
    discovery searches the resume keywords country by country (hundreds of company names would be
    thousands of searches) and the client rules keep only listed companies."""
    priority = list(priority or PRIORITY_PRESETS["company"])
    by_country = bool(company_preset) or "country" in priority
    accept: list[str] = []
    for loc in locations:
        for token in [loc["city"], loc["country"]]:
            for part in [p.strip() for p in (token or "").split(",") if p.strip()]:
                if part not in accept:
                    accept.append(part)
        if "paris" in _fold(loc["city"]):
            accept += [a for a in PARIS_AREA if a not in accept]
    accept += [a for a in ("Remote", "Télétravail") if a not in accept]
    french = any(loc["country_indeed"] == "france" for loc in locations)
    jobspy_locations = [jobspy_location(loc) for loc in locations]
    return {
        "defaults": {"country_indeed": jobspy_locations[0]["country_indeed"], "results_per_site": 20, "hours_old": 168},
        "sites": ["indeed", "linkedin"],
        # Company-only client: discovery searches each listed company by name (client.search_by);
        # these keyword queries are kept for reference and used only if search_by is "keywords".
        "queries": [{"query": q, "tier": 1} for q in queries],
        "locations": jobspy_locations,
        "location_accept": accept,
        "location_remote_only": [],
        "location_reject_non_remote": ["on-site only", "onsite only"],
        "location": {"primary": locations[0]["location"],
                     "accept_patterns": [loc["location"] for loc in locations]},
        **({"francetravail": {"type_contrat": ["CDI", "CDD"],
                               "max_per_query": 150}} if french else {}),
        "apec": {"enabled": False},
        "workday_max_tier": 1,
        "workday_location_filter": True,
        "client": {
            "companies": companies,
            **({"company_preset": company_preset} if company_preset else {}),
            "companies_only": True,
            # "company" = search each listed company by name; "keywords" = search the queries
            "search_by": "keywords" if by_country else "company",
            "priority": priority,
            "locations": [loc["city"] or loc["country"] for loc in locations],
            **({"countries": list(dict.fromkeys(loc["country"] for loc in locations))} if by_country else {}),
            "salary_min": salary_min,
            "salary_max": salary_max,
            "salary_hard_filter": True,
            **({"accept_recruiters": True, "recruiter_rank": 250} if accept_recruiters else {}),
            **({"exclude_agencies": True} if company_preset else {}),   # in-house (client-side) roles only
            "fx": {"CHF": 1.08, "GBP": 1.20, "USD": 0.92, "ISK": 0.00735},   # EUR per unit; update now and then
        },
    }


def _copy_operator_keys(operator_env: Path, dest: Path) -> list[str]:
    copied, lines = [], []
    if operator_env.exists():
        for line in operator_env.read_text(encoding="utf-8").splitlines():
            key = line.split("=", 1)[0].strip()
            if key in COPIED_KEYS and "=" in line and line.split("=", 1)[1].strip():
                lines.append(line.strip())
                copied.append(key)
    dest.write_text("# Copied from the operator's api_keys.env (LLM / France Travail only)\n"
                    + "\n".join(lines) + "\n", encoding="utf-8")
    return copied


def create_client(name: str, resume_pdf: bytes, companies_file: bytes | None, companies_filename: str,
                  locations: str | list, salary_min: int | None = None, salary_max: int | None = None,
                  facts: dict | None = None, languages: list[str] | None = None, root: Path | None = None,
                  operator_env: Path | None = None, llm=None, overwrite: bool = False,
                  company_preset: str | None = None, priority: str | list | None = None,
                  accept_recruiters: bool = False, experience_years: str | list | None = None,
                  min_employees: int | None = None) -> dict:
    """Create ~/ApplyPilot-clients/<slug>/ ready for `applypilot run discover`. Returns a summary."""
    from applypilot import config as _config
    root = Path(root or CLIENTS_ROOT)
    slug = slugify(name)
    folder = root / slug
    if folder.exists() and any(folder.iterdir()) and not overwrite:
        raise ClientSetupError(f"a client named '{slug}' already exists ({folder})")
    if salary_min and salary_max and salary_max < salary_min:
        raise ClientSetupError("the maximum salary is below the minimum")

    resume_text = extract_resume_text(resume_pdf)                 # validate inputs before any LLM call
    if company_preset:
        from applypilot.client import PRESETS
        if company_preset not in PRESETS:
            raise ClientSetupError(f"unknown company list {company_preset!r}")
    if not companies_file and not company_preset:
        raise ClientSetupError("give a company list file or choose the built-in list")
    companies = parse_company_list(companies_file, companies_filename) if companies_file else []
    if isinstance(priority, str):
        if priority not in PRIORITY_PRESETS:
            raise ClientSetupError(f"unknown priority {priority!r}")
        priority = PRIORITY_PRESETS[priority]
    locs = parse_locations(locations, (facts or {}).get("country") or "France")
    try:
        draft = draft_from_resume(resume_text, llm=llm, salary_min=salary_min)
    except TypeError:                      # a replaced draft function without the salary hint
        draft = draft_from_resume(resume_text, llm=llm)
    langs = languages or (["fr", "en"] if any(l["country_indeed"] == "france" for l in locs) else ["en"])
    queries = keywords_from_draft(draft, langs)
    if not queries:
        raise ClientSetupError("no search keywords could be drawn from the resume")
    profile = build_profile(draft, facts or {}, salary_min, salary_max, [l["country"] for l in locs])
    # The keywords judge the job content at scoring time (searching is done by company name)
    roles = list(profile["scoring"]["target_roles"])
    for q in queries:
        if q.lower() not in {r.lower() for r in roles}:
            roles.append(q)
    profile["scoring"]["target_roles"] = roles
    searches = build_searches(queries, [c["name"] for c in companies], locs, companies, salary_min, salary_max,
                              company_preset=company_preset, priority=priority, accept_recruiters=accept_recruiters)
    # French queries only where French is spoken (no point searching "Directeur Marketing" in Dublin)
    fr = {_fold(q) for q in ((draft.get("keywords") or {}).get("fr") or [])} - \
         {_fold(q) for q in ((draft.get("keywords") or {}).get("en") or [])}
    fr_markets = [l["label"] for l in searches["locations"] if l.get("country") in FRENCH_SPEAKING]
    if fr and fr_markets and len(fr_markets) < len(searches["locations"]):
        for q in searches["queries"]:
            if _fold(q["query"]) in fr:
                q["markets"] = fr_markets

    folder.mkdir(parents=True, exist_ok=True)
    (folder / "resume_fixed.pdf").write_bytes(resume_pdf)
    for fname in ("resume.txt", "resume_fixed.txt"):
        (folder / fname).write_text(resume_text + "\n", encoding="utf-8")
    try:      # re-creating a client keeps the password of the accounts already opened for him
        old_profile = json.loads((folder / "profile.json").read_text(encoding="utf-8"))
        profile["personal"]["password"] = str((old_profile.get("personal") or {}).get("password") or "")
    except (OSError, ValueError):
        pass
    (folder / "profile.json").write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ensure_account_password(folder)
    (folder / "searches.yaml").write_text(
        "# Generated by ApplyPilot client setup -- review queries / locations / client rules freely\n"
        + yaml.safe_dump(searches, allow_unicode=True, sort_keys=False, width=120), encoding="utf-8")
    copied = _copy_operator_keys(Path(operator_env or _config.ENV_PATH), folder / "api_keys.env")
    template = Path(__file__).resolve().parents[2] / "examples" / "run_settings.env"
    if template.exists():
        shutil.copy(template, folder / "run_settings.env")
    (folder / "chrome-workers" / "worker-0" / "Default").mkdir(parents=True, exist_ok=True)  # clean browser profile
    summary = {
        "slug": slug, "name": name, "folder": str(folder),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "companies": len(companies), "ranked": sum(1 for c in companies if "rank" in c),
        "company_preset": company_preset, "priority": searches["client"]["priority"],
        "accept_recruiters": bool(accept_recruiters),
        "locations": [l["location"] for l in locs], "queries": queries,
        "salary": [salary_min, salary_max], "missing_facts": missing_facts(profile), "keys_copied": copied,
    }
    (folder / "client.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if min_employees:
        set_client_option(folder, "min_employees", int(min_employees))
    if experience_years:
        set_client_option(folder, "experience_years",
                          experience_years if isinstance(experience_years, str) else str(experience_years))
    log.info("Client %s created in %s (%d companies, %d queries)", slug, folder, len(companies), len(queries))
    return summary


def list_clients(root: Path | None = None) -> list[dict]:
    root = Path(root or CLIENTS_ROOT)
    out = []
    for meta in sorted(root.glob("*/client.json")):
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        try:
            profile = json.loads((meta.parent / "profile.json").read_text(encoding="utf-8"))
            data["missing_facts"] = missing_facts(profile)
        except (OSError, json.JSONDecodeError):
            pass
        out.append(data)
    return out
