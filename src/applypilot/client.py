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

Priority (the order the apply queue follows), by default: company rank (Fortune Global 500 rank
from the client's list) > location (order of `locations`) > salary (in range, unknown, below) > fit.
`priority: [country, company, salary, fit]` changes the order; `countries` is then the ordered
country list (a posting in another country is excluded).

Other options of the client block:
  company_preset: global500_euronext100   # built-in list (data/companies_g500_euronext100.csv)
  accept_recruiters: true                  # recruitment-agency postings count as listed
  recruiter_rank: 250                      # their company rank in the priority
  fx: {CHF: 1.08, GBP: 1.20}               # EUR per unit, for salaries posted in other currencies
  experience_years: [7, 8]                 # keep postings whose stated requirement fits this range
  min_employees: 2000                      # employers known to be smaller are excluded
  title_words: [pricing]                   # more title words for searches on employers' career sites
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
        if isinstance(loc, dict) and loc.get("remote"):
            continue                            # "France, remote" next to cities is not the whole country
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


PRESETS = {"global500_euronext100": "companies_g500_euronext100.csv"}
_PRESET_CACHE: dict[str, list[dict]] = {}


def load_preset(name: str) -> list[dict]:
    """Built-in company list: [{name, rank, aliases, match}]."""
    if name not in PRESETS:
        raise ValueError(f"unknown company preset {name!r} (known: {', '.join(PRESETS)})")
    if name not in _PRESET_CACHE:
        import csv
        path = Path(__file__).parent / "data" / PRESETS[name]
        with path.open(encoding="utf-8") as f:
            _PRESET_CACHE[name] = [
                {"name": r["name"], "rank": int(r["rank"]), "match": r.get("match") or "auto",
                 "aliases": [a.strip() for a in (r.get("aliases") or "").split(";") if a.strip()],
                 **({"employees": int(r["employees"])} if (r.get("employees") or "").strip() else {})}
                for r in csv.DictReader(f)]
    return _PRESET_CACHE[name]


def client_companies(settings: dict | None) -> list:
    """The client's own companies, then the built-in preset (an explicit entry wins)."""
    if not settings:
        return []
    own = list(settings.get("companies") or [])
    preset = settings.get("company_preset")
    if preset:
        names = {normalize_company(c.get("name") if isinstance(c, dict) else c) for c in own}
        own += [c for c in load_preset(preset) if normalize_company(c["name"]) not in names]
    return own


# First words that are enough to know a company of the built-in list. Most are not: "Archer" is not Archer Daniels
# Midland, nor "Swiss" Swiss Re or "Capital" Capital One.
SHORT_NAMES = {
    "aeroports", "ahold", "airbus", "aker", "akzo", "amazon", "anheuser", "caixa", "coca", "cosco", "costco", "daimler", "dassault",
    "edeka", "elevance", "exxon", "galp", "goldman", "haier", "hewlett", "huawei", "hyundai", "idemitsu", "ingram", "intesa",
    "itau", "jardine", "jpmorgan", "lockheed", "lufthansa", "luxshare", "mercedes", "meta", "mitsubishi", "moet", "nestle",
    "northrop", "novo", "pernod", "procter", "publicis", "publix", "quanta", "rosneft", "sartorius", "schneider", "siemens",
    "sncf", "suncor", "sumitomo", "tata", "thermo", "toyota", "unibail", "veolia", "verizon", "wolters",
}


def build_company_index(companies: list) -> list[tuple[str, int, str, str]]:
    """[(normalized alias, rank, canonical name, match mode)], longest alias first.

    Match modes: "contains" (the default for a client's own list: the name anywhere in the
    posting's company), "prefix" (the posting's company starts with it: built-in single-word
    names, so "Roche" is not found in "La Roche-Posay"), "name" (built-in names of several words:
    also their beginning, "Goldman Sachs" for "Goldman Sachs Group"), "exact" (ordinary words such as
    "Target" or "Orange": only that exact company name). An alias written "=Citi" is always exact."""
    index: list[tuple[str, int, str, str]] = []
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
        match = str(item.get("match") or "contains")
        for alias in [name, *(item.get("aliases") or [])]:
            norm = normalize_company(alias)
            if not norm:
                continue
            mode = "exact" if str(alias).startswith("=") else match
            if mode == "auto":
                mode = "prefix" if len(norm.split()) == 1 else "name"
            index.append((norm, rank, name, mode))
    index.sort(key=lambda t: -len(t[0]))
    return index


def match_company(company: str | None, index: list) -> tuple[int, str] | None:
    """(rank, canonical name) when the posting's company is on the list."""
    norm = normalize_company(company)
    if not norm:
        return None
    padded = f" {norm} "
    compact = norm.replace(" ", "")
    words = norm.split()
    prefixes = {"".join(words[:k]) for k in range(1, len(words) + 1)}
    for entry in index:
        alias, rank, name = entry[0], entry[1], entry[2]
        mode = entry[3] if len(entry) > 3 else "contains"
        a_compact = alias.replace(" ", "")
        if norm == alias or compact == a_compact:
            return rank, name
        if mode == "exact":
            continue
        if mode == "prefix":
            if padded.startswith(f" {alias} ") or a_compact in prefixes:
                return rank, name
            continue
        if f" {alias} " in padded:
            return rank, name
        if mode == "name":
            if alias.startswith(f"{norm} ") and (len(words) > 1 or norm in SHORT_NAMES):
                return rank, name
        elif len(norm) >= 4 and f" {norm} " in f" {alias} ":
            return rank, name
        if a_compact in prefixes:
            return rank, name   # "LOREAL Paris" vs "L'Oréal", "Total Energies" vs "TotalEnergies"
    return None


# ── recruitment agencies ─────────────────────────────────────────────────────

RECRUITERS = [
    "Michael Page", "Page Executive", "Page Personnel", "PageGroup", "Page Group", "Hays", "Robert Walters",
    "Walters People", "Robert Half", "Protiviti", "Korn Ferry", "Egon Zehnder", "Spencer Stuart",
    "Heidrick & Struggles", "Russell Reynolds", "Odgers Berndtson", "Boyden", "Hudson", "Morgan McKinley",
    "Harvey Nash", "Badenoch + Clark", "Badenoch & Clark", "Kienbaum", "Mercuri Urval", "Approach People",
    "Selby Jennings", "Phaidon International", "Huxley", "Oliver James", "Sanderson", "Harnham", "Hydrogen Group",
    "Fed Finance", "Fed Group", "Fed Legal", "Expectra", "Randstad Professionals", "Randstad Search",
    "Adecco", "Spring Professional", "LHH", "Kelly Services", "Experis", "Manpower", "Hudson RPO",
    "Grafton Recruitment", "Sigmar Recruitment", "Collins McNicholas", "Lincoln Recruitment", "Kforce",
    "Stanton Chase", "Eric Salmon", "Eric Salmon & Partners", "Leaders Trust", "Vidal Associates",
    "Nicholson International", "Bluehill", "Cooper Parry", "Hunters Group", "Talentis", "Lynx RH",
    "Cabinet Hays", "Robert Walters France", "Antal", "Austin Fraser", "Frazer Jones", "Goodman Masson",
    "Marks Sattin", "Venquis", "Barclay Simpson", "Vertex", "Glocomms", "Fintellect", "Nigel Wright",
    "Jefferson Frank", "Nigel Frank", "Mason Frank", "Tenth Revolution Group", "Computer Futures",
    "Progressive Recruitment", "Real Staffing", "SThree", "Proclinical", "Optimus Search", "Coburg Banks",
]
_RECRUITER_WORDS = ("recruitment", "recruiting", "recruiters", "executive search", "headhunt", "recrutement",
                    "personalberatung", "staffing", "search partners", "talent acquisition partners",
                    "selection", "personaldienstleistung", "chasseur de tetes", "chasseurs de tetes")


def is_recruiter(company: str | None, extra: list | None = None) -> bool:
    """A recruitment agency or executive-search firm (the real employer is usually not named)."""
    norm = normalize_company(company)
    if not norm:
        return False
    padded = f" {norm} "
    for name in [*RECRUITERS, *(extra or [])]:
        n = normalize_company(name)
        if n and (norm == n or padded.startswith(f" {n} ")):
            return True
    return any(f" {normalize_company(w)} " in padded for w in _RECRUITER_WORDS)


# ── countries ────────────────────────────────────────────────────────────────

# Country display name (as in the client's `countries`) -> folded names, then cities
_COUNTRY_NAMES = {
    "Switzerland": ["switzerland", "suisse", "schweiz", "svizzera", "confederation suisse"],
    "Ireland": ["ireland", "irlande", "eire", "republic of ireland"],
    "Iceland": ["iceland", "islande", "island iceland"],
    "Luxembourg": ["luxembourg", "luxemburg", "grand duchy of luxembourg"],
    "Monaco": ["monaco", "principality of monaco", "principaute de monaco"],
    "Belgium": ["belgium", "belgique", "belgie", "belgien"],
    "United Kingdom": ["united kingdom", "royaume uni", "great britain", "england", "scotland", "wales",
                       "northern ireland"],
    "France": ["france"],
    "Canada": ["canada", "ontario", "quebec", "british columbia", "colombie britannique", "alberta",
               "nova scotia", "manitoba"],
    # Other countries are recognised too, so a posting there is known to be outside the client's list
    "United States": ["united states", "usa", "united states of america", "etats unis"],
    "Germany": ["germany", "deutschland", "allemagne"], "Netherlands": ["netherlands", "nederland", "pays bas"],
    "Spain": ["spain", "espana", "espagne"], "Italy": ["italy", "italia", "italie"], "Austria": ["austria", "osterreich"],
    "Portugal": ["portugal"], "Sweden": ["sweden", "sverige"], "Denmark": ["denmark", "danmark"],
    "Norway": ["norway", "norge"], "Poland": ["poland", "polska"], "India": ["india"],
    "Singapore": ["singapore"], "United Arab Emirates": ["united arab emirates", "uae"],
}
# The rest of the world, only to know that a posting is not in the client's countries (";" separates spellings)
_ELSEWHERE = {n: names.split(";")[0].title() for names in (
    "japan;japon;tokyo;osaka", "china;chine;shanghai;beijing;shenzhen", "hong kong;hong kong sar", "taiwan", "south korea;"
    "korea;republic of korea;coree du sud;seoul", "australia;australie;sydney;melbourne", "new zealand;nouvelle zelande",
    "brazil;brasil;bresil;sao paulo", "mexico;mexique", "argentina;argentine", "chile;chili", "colombia;colombie", "peru;perou",
    "costa rica", "panama", "puerto rico", "ecuador", "uruguay", "guatemala", "dominican republic", "finland;finlande;suomi",
    "czech republic;czechia;republique tcheque", "slovakia;slovaquie", "hungary;hongrie", "romania;roumanie", "bulgaria;bulgarie",
    "greece;grece", "croatia;croatie", "slovenia;slovenie", "serbia;serbie", "bosnia and herzegovina", "albania", "north macedonia",
    "estonia;estonie", "latvia;lettonie", "lithuania;lituanie", "ukraine", "russia;russian federation;russie", "belarus",
    "turkey;turkiye;turquie;istanbul", "cyprus;chypre", "malta;malte", "israel", "saudi arabia;arabie saoudite;riyadh", "qatar",
    "kuwait;koweit", "bahrain", "oman", "jordan", "lebanon;liban", "iraq", "egypt;egypte;cairo", "morocco;maroc;casablanca",
    "tunisia;tunisie", "algeria;algerie", "south africa;afrique du sud;johannesburg", "nigeria", "kenya", "ghana", "senegal",
    "ivory coast;cote d ivoire", "cameroon;cameroun", "ethiopia", "pakistan", "bangladesh", "sri lanka", "nepal",
    "thailand;thailande;bangkok", "vietnam;viet nam", "malaysia;malaisie;kuala lumpur", "indonesia;indonesie;jakarta",
    "philippines;manila", "kazakhstan", "uzbekistan", "azerbaijan", "armenia", "georgia", "liechtenstein", "andorra",
    "bangalore;bengaluru;hyderabad;mumbai;gurgaon;pune", "dubai;abu dhabi") for n in names.split(";")}
_COUNTRY_CITIES = {
    "Switzerland": ["zurich", "geneva", "geneve", "genf", "basel", "bale", "lausanne", "bern", "berne", "zug",
                    "lugano", "lucerne", "luzern", "winterthur", "st gallen", "neuchatel", "nyon", "baar",
                    "schaffhausen", "aarau", "rotkreuz", "vevey", "montreux", "rolle", "plan les ouates"],
    "Ireland": ["dublin", "cork", "galway", "limerick", "waterford", "county dublin", "co dublin", "kildare",
                "athlone", "sligo", "drogheda", "dundalk", "kilkenny"],
    "Iceland": ["reykjavik", "kopavogur", "hafnarfjordur", "akureyri", "gardabaer"],
    "Luxembourg": ["esch sur alzette", "kirchberg", "strassen", "bertrange", "leudelange", "munsbach",
                   "contern", "betzdorf", "luxembourg city", "ville de luxembourg"],
    "Monaco": ["monte carlo", "fontvieille", "la condamine"],
    "Belgium": ["brussels", "bruxelles", "brussel", "antwerp", "anvers", "antwerpen", "ghent", "gand", "gent",
                "liege", "leuven", "louvain", "namur", "charleroi", "mechelen", "wavre", "zaventem", "diegem",
                "mons", "aalst", "hasselt", "bruges", "brugge", "louvain la neuve", "brussels region", "flanders", "wallonia"],
    "United Kingdom": ["london", "londres", "manchester", "birmingham", "edinburgh", "glasgow", "leeds",
                       "bristol", "cambridge", "oxford", "reading", "belfast", "cardiff", "liverpool", "sheffield",
                       "newcastle", "nottingham", "milton keynes", "slough", "guildford", "canary wharf",
                       "city of london", "greater london", "aberdeen"],
    "Canada": ["toronto", "montreal", "vancouver", "calgary", "ottawa", "mississauga", "edmonton", "waterloo",
               "laval", "gatineau", "halifax", "winnipeg", "quebec city", "ville de quebec", "markham", "burnaby",
               "oakville", "brampton", "kitchener"],
    "France": ["paris", "lyon", "marseille", "toulouse", "nantes", "strasbourg", "montpellier", "bordeaux",
               "lille", "rennes", "grenoble", "la defense", "ile de france", "courbevoie", "puteaux", "nanterre",
               "boulogne billancourt", "issy les moulineaux", "levallois perret", "neuilly sur seine",
               "saint denis", "sophia antipolis", "aix en provence"],
}
# A two-letter code counts only as the last part of the location ("Zürich, ZH", "Dublin, IE")
_COUNTRY_CODES = {"us": "United States", "de": "Germany", "nl": "Netherlands", "es": "Spain", "it": "Italy",
                  "ch": "Switzerland", "ie": "Ireland", "is": "Iceland", "lu": "Luxembourg", "mc": "Monaco",
                  "be": "Belgium", "uk": "United Kingdom", "gb": "United Kingdom", "fr": "France",
                  "zh": "Switzerland", "ge": "Switzerland", "vd": "Switzerland", "bs": "Switzerland",
                  "bl": "Switzerland", "zg": "Switzerland", "ti": "Switzerland", "sg": "Switzerland",
                  "ag": "Switzerland", "ne": "Switzerland", "sz": "Switzerland", "vs": "Switzerland",
                  "on": "Canada", "qc": "Canada", "bc": "Canada", "ab": "Canada", "ns": "Canada", "mb": "Canada"}


_UNAMBIGUOUS_CODES = {"us", "de", "nl", "es", "it", "uk", "gb", "ie", "is", "mc", "ch"}


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text or ""))
    # typographic punctuation separates words like its plain form ("doesn’t", "Marketing–Digital")
    text = "".join(" " if ord(c) > 127 and unicodedata.category(c)[0] in "PSZ" else c for c in text)
    text = text.encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def _named_country(folded: str) -> str | None:
    """Country named in a text (names of five letters or more: "peru" or "oman" may be part of something else)."""
    for country, names in _COUNTRY_NAMES.items():
        if any(len(n) > 4 and f" {n} " in folded for n in names):
            return country
    return next((c for n, c in _ELSEWHERE.items() if len(n) > 4 and f" {n} " in folded), None)


def detect_country(location: str | None) -> str | None:
    """Country of a posting from its location text ("Zürich, ZH" -> Switzerland); None if unknown.
    Country names win over cities, cities over codes."""
    if not location:
        return None
    parts = [_fold(x) for x in re.split(r"[,/|()]+", str(location)) if _fold(x)]
    if not parts:
        return None
    folded = f" {' '.join(parts)} "
    for part in reversed(parts):
        for country, names in _COUNTRY_NAMES.items():
            if part in names:
                return country
    named = next((_ELSEWHERE[p] for p in reversed(parts) if p in _ELSEWHERE), None) or _named_country(folded)
    if named:
        return named
    if len(parts) > 1 and parts[-1] in _UNAMBIGUOUS_CODES:
        return _COUNTRY_CODES[parts[-1]]         # "Paris, Texas, US"
    for country, cities in _COUNTRY_CITIES.items():
        if any(f" {c} " in folded for c in cities):
            return country
    last = parts[-1].split()[-1] if parts[-1].split() else ""
    if len(parts) > 1 or len(parts[-1]) == 2:
        return _COUNTRY_CODES.get(last if len(parts) > 1 else parts[-1])
    return None


# ── salary ───────────────────────────────────────────────────────────────────

_NUM = re.compile(r"(\d{1,3}(?:[\u00a0\u202f .,]\d{3})+|\d+(?:[.,]\d+)?)\s*(k|K)?")

# EUR per unit (Banque de France, 7 Dec 2026; override with client.fx)
FX_TO_EUR = {"EUR": 1.0, "CHF": 1.08, "GBP": 1.20, "USD": 0.92, "ISK": 0.00735, "CAD": 0.64}


def salary_currency(text: str | None) -> str:
    t = str(text or "")
    if re.search(r"CHF|SFr|\bFr\.", t):
        return "CHF"
    if "£" in t or re.search(r"(?<![A-Za-z])GBP(?![A-Za-z])", t):
        return "GBP"
    if re.search(r"(?<![A-Za-z])CAD(?![A-Za-z])|\bC\$|CA\$|\$\s?CA\b|\$CAD", t):
        return "CAD"
    if re.search(r"(?<![A-Za-z])ISK(?![A-Za-z])|\bkr\b|króna|krónur", t):
        return "ISK"
    if re.search(r"US\$|(?<![A-Za-z])USD(?![A-Za-z])", t) or ("$" in t and "€" not in t):
        return "USD"
    return "EUR"


def parse_salary(text: str | None, fx: dict | None = None) -> tuple[float, float] | None:
    """(low, high) yearly gross in EUR from a free-text salary; None when unknown.
    Amounts in CHF, GBP, USD or ISK are converted with FX_TO_EUR (or `fx`)."""
    if not text:
        return None
    t = str(text)
    low = t.lower()
    rate = {**FX_TO_EUR, **{k.upper(): float(v) for k, v in (fx or {}).items()}}.get(salary_currency(t), 1.0)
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
    elif hi < 1000 and rate > 0.1:       # "45-55" with no unit: thousands per year
        factor = 1000
    elif hi < 10000 and rate > 0.1 and not re.search(r"year|an\b|annuel|annual|/yr", low):
        factor = 12                      # "2 500 €" alone is a monthly wage in France
    else:
        factor = 1
    return lo * factor * rate, hi * factor * rate


_AMOUNT = r"(?:\d{1,3}(?:[\u00a0\u202f .,]\d{3})+|\d{4,6}|\d{2,3}(?=\s*(?:k|-|–|/|à|a|et|to|and)))(?:,\d{1,2})?\s*(?:k\s*(?:€|eur\w*)?|€|eur\w*)?"
_SALARY_RANGE = re.compile(rf"(?<![\d.,])({_AMOUNT}\s*(?:brut\w*\s*)?(?:-|–|/|à|a|et|to|and)\s*{_AMOUNT})([^\n.;]{{0,40}})", re.I)
_PAY_WORDS = re.compile(r"salai|r[ée]mun[ée]r|\bbrut|salary|package|annuel|par mois|/\s*mois|par an\b|/\s*an\b|per year", re.I)


def salary_in_text(text: str | None) -> str | None:
    """A pay range written in the posting ("de 2 200 € à 3 000 € brut par mois"), None when there is none."""
    t = str(text or "")
    for m in _SALARY_RANGE.finditer(t):
        found = " ".join(m.group(1).split())
        if re.search(r"k|€|eur", found, re.I) and _PAY_WORDS.search(t[max(0, m.start() - 60):m.end()]):
            parsed = parse_salary(found)              # small amounts without a unit count as a monthly wage
            if parsed and 12000 <= parsed[1] <= 400000:
                return found + (" par mois" if re.search(r"mois|month", m.group(2), re.I) and "k" not in found.lower()
                                and parsed[1] < 120000 and _monthly_size(found) else "")
    return None


def _monthly_size(found: str) -> bool:
    """Amounts that can only be a wage per month (below 10,000)."""
    yearly = parse_salary(found + " par an")
    return bool(yearly) and yearly[1] < 10000


def _posted_top(row, settings: dict) -> tuple[str, float] | None:
    """(posted salary, its upper end in EUR a year). client.salary_in_text also reads the description, and then
    counts a monthly wage thirteen times: a 13th month is common in France and often not mentioned."""
    posted = row["salary"]
    in_text = settings.get("salary_in_text")
    if not posted and in_text:
        posted = salary_in_text(row["full_description"] or row["description"])
    parsed = parse_salary(posted, settings.get("fx"))
    if not parsed:
        return None
    monthly = in_text and re.search(r"month|mois|mensuel|/mo\b", str(posted), re.I)
    return posted, parsed[1] * (13 / 12 if monthly else 1)


# ── filters and priority ─────────────────────────────────────────────────────

def _location_index(location: str | None, locations: list[str]) -> int:
    loc = normalize_company(location)  # same accent/punctuation folding
    for i, wanted in enumerate(locations or []):
        w = normalize_company(wanted)
        if w and f" {w} " in f" {loc} ":
            return i
    return UNKNOWN_LOCATION


def _salary_bucket(salary: str | None, settings: dict) -> int:
    parsed = parse_salary(salary, settings.get("fx"))
    floor = settings.get("salary_min")
    if parsed is None or not floor:
        return 1
    return 0 if parsed[1] >= float(floor) else 2


def client_countries(settings: dict) -> list[str]:
    """Ordered country list of the client (display names as detect_country returns them)."""
    out = []
    for c in settings.get("countries") or []:
        name = detect_country(str(c)) or str(c).strip()
        if name and name not in out:
            out.append(name)
    return out


def job_country(row) -> str | None:
    """The posting's country: from its location text, else the country it was searched in, else its title."""
    keys = row.keys() if hasattr(row, "keys") else []
    found = detect_country(row["location"] if "location" in keys else None)
    found = found or (row["country"] if "country" in keys else None)
    return found or (_named_country(f" {_fold(row['title'])} ") if "title" in keys else None)


def _company_rank(row, index, settings) -> tuple[int, str]:
    """(rank, label): the list rank, the recruiter rank for an agency posting, else unlisted."""
    company = row["company"] or (row["site"] if row["strategy"] == "workday_api" else None)
    m = match_company(company, index)
    if m:
        return min(m[0], UNLISTED_RANK), m[1]
    if settings.get("accept_recruiters") and is_recruiter(company, settings.get("recruiters")):
        return min(int(settings.get("recruiter_rank", 250)), UNLISTED_RANK), "recruiter"
    return UNLISTED_RANK, ""


# Titles never applied to in client mode (before any LLM call). JUNIOR_TITLES apply too when the
# client's salary floor is at least SENIOR_FLOOR_EUR. With client.level "junior" the first-job programmes
# stay in and LEADER_TITLES go out. Override with client.exclude_titles (regexes).
STUDENT_TITLES = [
    r"^stage\b", r"\bstage\s*(de|en|d'|-|–|:|\(|\d)", r"\(\s*stage\b", r"\s[-–|/]\s*stage\b", r"\bstagiaire",
    r"\bintern\b", r"\binterns\b", r"\binternship", r"\balternan", r"\bapprenti", r"\bapprenticeship",
    r"\bwerkstudent", r"\bworking student", r"\bpraktik", r"\btirocin", r"\bwork[- ]study",
    r"\bcontrat de professionnalisation",
]
FIRST_JOB_TITLES = [r"\btrainee", r"\bv\.?i\.?e\b", r"\bgraduate (programme|program|scheme)"]
INTERNSHIP_TITLES = STUDENT_TITLES + FIRST_JOB_TITLES
LEADER_TITLES = [r"^(?!.*\bassist).*\b(?:director|directeur|directrice|head of|vice[- ]president|vp|chief)\b"]
JUNIOR_TITLES = [
    r"\bjunior\b", r"\bjr\b", r"\bassistant\b", r"\bassistante\b", r"\bassistant\(e\)", r"\bentry[- ]level",
    r"\bsales development representative", r"\bsdr\b", r"\bbdr\b", r"\bcdd\b.{0,12}\b\d+\s*mois",
]
SENIOR_FLOOR_EUR = 70000

# Agency side (乙方): advertising / media / PR / marketing agencies and consulting / IT-services firms.
# With client.exclude_agencies (default on with the built-in company list) their postings are excluded
# before scoring, and the scorer caps agency-side roles anywhere. Extend with client.agencies.
AGENCIES = [
    "Publicis", "Publicis Groupe", "Publicis Media", "Publicis Sapient", "Sapient", "Havas", "WPP", "Omnicom",
    "Interpublic", "IPG Mediabrands", "Dentsu", "Ogilvy", "GroupM", "Mindshare", "Wavemaker", "EssenceMediacom",
    "Saatchi", "Leo Burnett", "BBDO", "DDB", "TBWA", "McCann", "Edelman", "Weber Shandwick", "Brunswick",
    "FleishmanHillard", "Hill & Knowlton", "Accenture", "Accenture Song", "Capgemini", "Capgemini Invent", "frog",
    "Merkle", "Razorfish", "Digitas", "Starcom", "Zenith", "Spark Foundry", "MullenLowe", "FCB", "VML", "VMLY&R",
    "Wunderman", "AKQA", "Isobar", "iProspect", "Jellyfish", "Croud", "Artefact", "fifty-five", "Converteo",
    "Deloitte Digital", "Monks", "Media.Monks", "S4 Capital", "Stagwell", "Initiative Media", "Carat",
    "OMD", "PHD Media", "Hearts & Science", "Assembly Global", "Teads", "Criteo",
]
_AGENCY_WORDS = ("advertising agency", "media agency", "marketing agency", "digital agency", "creative agency",
                 "agence de communication", "agence digitale", "agence media", "agence de publicite", "pr agency")


def is_agency(company: str | None, extra: list | None = None) -> bool:
    """An agency-side employer (ad / media / PR / marketing agency, consulting or IT-services firm)."""
    norm = normalize_company(company)
    if not norm:
        return False
    padded = f" {norm} "
    for name in [*AGENCIES, *(extra or [])]:
        n = normalize_company(name)
        if n and (norm == n or padded.startswith(f" {n} ")):
            return True
    return any(f" {normalize_company(w)} " in padded for w in _AGENCY_WORDS)


def excludes_agencies(settings: dict) -> bool:
    value = settings.get("exclude_agencies")
    return bool(settings.get("company_preset")) if value is None else bool(value)


def is_junior(settings: dict) -> bool:
    """client.level "junior": someone looking for a first job (`applypilot my setup`)."""
    return str(settings.get("level") or "").lower() == "junior"


def excluded_title(title: str | None, settings: dict) -> str | None:
    """The pattern a title matches when the client never wants such a role, else None."""
    t = unicodedata.normalize("NFKC", str(title or "")).lower().strip()
    if not t:
        return None
    patterns = settings.get("exclude_titles")
    if patterns is None:
        if is_junior(settings):
            patterns = STUDENT_TITLES + LEADER_TITLES
        else:
            patterns = list(INTERNSHIP_TITLES)
        try:
            if float(settings.get("salary_min") or 0) >= SENIOR_FLOOR_EUR:
                patterns += JUNIOR_TITLES
        except (TypeError, ValueError):
            pass
    for p in patterns:
        try:
            if re.search(p, t):
                return p
        except re.error:
            if p.lower() in t:
                return p
    return None


# ── company size ─────────────────────────────────────────────────────────────

def parse_employees(value) -> tuple[int, int | None] | None:
    """(low, high) headcount from 12000, "10,000+", "1,001 to 5,000", "5k-10k", "2 000 salariés"; None if unknown.
    high None = open-ended."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(value), int(value)
    t = str(value).lower().replace("\u00a0", " ").replace("\u202f", " ")
    nums = []
    for m in re.finditer(r"(\d{1,3}(?:[ ,.]\d{3})+|\d+)\s*(k)?", t):
        n = int(re.sub(r"[ ,.]", "", m.group(1)))
        nums.append(n * 1000 if m.group(2) else n)
    if not nums:
        return None
    if "+" in t or "more than" in t or "plus de" in t or "over" in t:
        return max(nums), None
    if len(nums) >= 2:
        return min(nums), max(nums)
    return nums[0], nums[0]


def company_sizes(settings: dict) -> dict[str, int]:
    """Canonical company name -> employees, from the client's list and the built-in list."""
    out = {}
    for item in client_companies(settings):
        if isinstance(item, dict) and item.get("employees") not in (None, ""):
            size = parse_employees(item["employees"])
            if size:
                out[item["name"]] = size[1] if size[1] is not None else size[0]
    return out


def asks_size(settings: dict) -> bool:
    """A minimum company size without a list of employers: the size of each one has to be shown."""
    return bool(settings.get("min_employees")) and not settings.get("companies_only", True)


def too_small(row, matched_name: str | None, sizes: dict, minimum: int) -> str | None:
    """Why the employer is below the client's minimum headcount, else None (unknown sizes are kept).
    Built-in list members without a figure have well over 2,000 employees."""
    if not minimum:
        return None
    known = sizes.get(matched_name) if matched_name else None
    if known is not None:
        return f"{matched_name} has about {known:,} employees (client minimum {minimum:,})" if known < minimum else None
    keys = row.keys() if hasattr(row, "keys") else []
    size = parse_employees(row["company_employees"]) if "company_employees" in keys else None
    if size:
        lo, hi = size
        top = hi if hi is not None else None
        if top is not None and top < minimum:
            return f"company size {row['company_employees']} employees (client minimum {minimum:,})"
    return None


# ── experience asked by the posting ─────────────────────────────────────────

_YEARS = r"(?:years?|yrs?|ans|années|annees|jahre[n]?|anni|años|anos|jaar)"
_EXP = r"(?:experience|expérience|experiencia|erfahrung|esperienza|ervaring|exp\b|track record|background|in (?:a |an )?[a-z])"
_RANGE = re.compile(r"(?<![\d.,])(\d{1,2})\s*(?:\+\s*)?(?:-|–|—|to|à|a|bis|tot)\s*(\d{1,2})\s*\+?\s*" + _YEARS, re.I)
_PLUS = re.compile(r"(?:(?:minimum|min\.?|at least|au moins|mindestens|almeno|over|more than|plus de)\s*(?:of\s*)?)?"
                   r"(?<![\d.,])(\d{1,2})\s*(\+|plus)?\s*" + _YEARS, re.I)


# "between 10 and 15 years" is a range as well
_BETWEEN = re.compile(r"\b(?:between|entre|zwischen)\s+(\d{1,2})\s*(?:and|et|und)\s*(\d{1,2})\s*" + _YEARS, re.I)

# Years that are no requirement: the employer about itself ("with over 30 years of experience, we ..."), an age,
# a length of service. A posting kept by mistake is still read by the AI; one excluded by mistake is lost.
_ASKED = re.compile(r"\b(?:you|your|you'll|candidates?|applicants?|profile|minimum|min|at least|requires?|required|requirements?|must|"
                    r"need(?:s|ed)?|seek(?:ing)?|looking for|someone|ideally|proven|demonstrated|qualifications?|"
                    r"vous|votre|vos|candidate?s?|profil|au moins|justifie[zr]?|exige[es]*|requis[es]*|recherch\w*|"
                    r"sie|ihre?|mindestens|bewerber\w*|minimaal|je|jij|jouw)\b", re.I)
_ASKED_AFTER = re.compile(r"\b(?:required|preferred|requis|exig[ée]\w*|erforderlich|is a must)\b", re.I)
_EMPLOYER = re.compile(r"\b(?:we|we're|we've|our|us|company|group|firm|founded|established|past|last|since|"
                       r"nous|notre|nos|groupe|entreprise|fond[ée]e?|depuis|derni[eè]res|wir|unsere?r?|unternehmen|seit|"
                       r"wij|ons|onze|sinds)\b|\bis (?:a|an|the|one of)\b|\best (?:un|une|le|la|l')", re.I)
_EMPLOYER_AFTER = re.compile(r"\b(?:we|nous|notre (?:groupe|entreprise)|wir|wij)\b|\bis (?:a|an|the|one of)\b", re.I)
_OWN_YEARS = re.compile(r"\b(?:our|its|their|notre|nos|ses|leurs?|unsere[nr]?|onze)\s+(?:(?:over|more than|nearly|almost|plus de|über)\s+)?$", re.I)
_NOT_ASKED_AFTER = re.compile(
    r"^\W{0,2}(?:s\b)?\W{0,2}(?:old\b|of age\b|r[ée]volus\b|alt\b|ago\b|(?:of |d')?(?:our |its )?(?:history|histoire|heritage|seniority|"
    r"anciennet[ée])\b|(?:of |d')(?:our |its )?(?:tradition|innovation|growth|excellence|success|service)\b|"
    r"(?:in|with|at|of service (?:in|with|at)) (?:the|our) (?:company|group|business)\b|"
    r"(?:of |d['e] ?)?(?:higher |university )?(?:education|stud(?:y|ies)|[ée]tudes)\b)", re.I)
# "up to 5 years", "jusqu'à 5 ans", "5 ans maximum": beginners are welcome
_AT_MOST = re.compile(r"\b(?:up to|at most|no more than|less than|under|max(?:\.|imum)?(?: of)?|jusqu'[àa]|moins de|"
                      r"maximum de|bis zu|höchstens|weniger als)\s*$", re.I)
_AT_MOST_AFTER = re.compile(r"^\s*(?:max\b|maximum\b|or less\b|ou moins\b|at most\b)", re.I)
LONG_CAREER = 20            # nobody asks for that much without saying so ("at least 20 years")


def _is_asked(t: str, start: int, end: int, years: int) -> bool:
    """Whether the years at t[start:end] are something the posting asks of the candidate."""
    head = re.split(r"[.!?;\u2022]\s|\n", t[max(0, start - 200):start])[-1]
    tail = re.split(r"[.!?;\u2022](?:\s|$)|\n", t[end:end + 200])[0]
    if _NOT_ASKED_AFTER.match(tail) or _OWN_YEARS.search(head) or _AT_MOST.search(head) or _AT_MOST_AFTER.match(tail):
        return False
    # the cue may be part of the match itself ("minimum 10 years")
    if _ASKED.search(head + t[start:end]) or _ASKED_AFTER.search(tail):
        return True
    return years < LONG_CAREER and not _EMPLOYER.search(head) and not _EMPLOYER_AFTER.search(tail)


def experience_required(text: str | None) -> tuple[int, int | None] | None:
    """(min, max) years of experience a posting asks for (max None = "X+ years"); None if not stated.
    The most demanding mention wins ("8+ years in marketing, 3+ years managing a team" -> (8, None)).
    What the employer says about itself ("over 30 years of experience in coffee") does not count."""
    if not text:
        return None
    t = unicodedata.normalize("NFKC", str(text)).replace("\u2019", "'")
    found: list[tuple[int, int | None]] = []
    ranges = [*_BETWEEN.finditer(t), *_RANGE.finditer(t)]
    for m in ranges:
        tail = t[m.end():m.end() + 80].lower()
        head = t[max(0, m.start() - 60):m.start()].lower()
        lo, hi = int(m.group(1)), int(m.group(2))
        if lo <= hi <= 30 and (re.search(_EXP, tail) or re.search(_EXP, head)) and _is_asked(t, m.start(), m.end(), lo):
            found.append((lo, hi))
    for m in _PLUS.finditer(t):
        if any(r.start() <= m.start() < r.end() for r in ranges):
            continue
        tail = t[m.end():m.end() + 80].lower()
        head = t[max(0, m.start() - 60):m.start()].lower()
        n = int(m.group(1))
        if 1 <= n <= 30 and (re.search(_EXP, tail) or re.search(_EXP, head)) and _is_asked(t, m.start(), m.end(), n):
            found.append((n, None))
    if not found:
        return None
    return max(found, key=lambda x: x[0])


def experience_mismatch(text: str | None, wanted: list | tuple | None) -> str | None:
    """Why a posting's experience requirement is outside the client's range, else None.
    Kept: requirements compatible with the range (7-8 wanted: "5+", "7+", "5-8", "8-10" are kept,
    "10+", "12 years", "3-5" are not). A posting that states nothing is kept."""
    if not wanted:
        return None
    try:
        lo_w, hi_w = int(wanted[0]), int(wanted[-1])
    except (TypeError, ValueError, IndexError):
        return None
    req = experience_required(text)
    if not req:
        return None
    lo, hi = req
    if lo > hi_w:
        return f"asks for {lo}{'+' if hi is None else f'-{hi}'} years of experience (client: {lo_w}-{hi_w})"
    if hi is not None and hi < lo_w:
        return f"asks for {lo}-{hi} years of experience (client: {lo_w}-{hi_w})"
    return None


def experience_range(settings: dict) -> list[int] | None:
    raw = settings.get("experience_years")
    if raw in (None, "", []):
        return None
    if isinstance(raw, str):
        nums = [int(x) for x in re.findall(r"\d{1,2}", raw)]
    elif isinstance(raw, (int, float)):
        nums = [int(raw)]
    else:
        nums = [int(x) for x in raw]
    return [min(nums), max(nums)] if nums else None


# The AI took points off for a requirement of 9 to 14 years, or "a decade"
_YEARS_REASON = re.compile(r"\b(?:9|1[0-4])\s*\+?\s*(?:(?:-|\u2013|to)\s*\d+\s*\+?\s*)?(?:years|yrs|ans)\b|\bdecade\b", re.I)


def reopen_postings(conn, experience_changed: bool = False) -> dict:
    """After a change of the client's rules: judge the excluded postings again, and let the AI score those that
    now pass. With `experience_changed`, also those it marked down for the years they ask for."""
    marked = EXCLUDED_PREFIX + "%"
    excluded = "SELECT url FROM jobs WHERE score_reasoning LIKE ? AND apply_status IS NULL"
    before = {r[0] for r in conn.execute(excluded, (marked,))}
    blank = "UPDATE jobs SET fit_score = NULL, score_reasoning = NULL, scored_at = NULL, priority_rank = NULL WHERE "
    conn.execute(blank + "score_reasoning LIKE ? AND apply_status IS NULL", (marked,))
    apply_client_filters(conn)
    back = before - {r[0] for r in conn.execute(excluded, (marked,))}
    again = []
    if experience_changed:
        again = [r[0] for r in conn.execute("SELECT url, score_reasoning FROM jobs WHERE fit_score BETWEEN 1 AND 5 "
                                            "AND apply_status IS NULL AND score_reasoning NOT LIKE ?", (marked,))
                 if _YEARS_REASON.search(r[1] or "")]
        conn.executemany(blank + "url = ?", [(u,) for u in again])
    conn.commit()
    return {"back": len(back), "again": len(again)}


def apply_client_filters(conn=None, cfg: dict | None = None) -> dict:
    """Exclude postings that break the client's rules (before scoring). Returns counts."""
    settings = client_settings(cfg)
    stats = {"checked": 0, "excluded_company": 0, "excluded_salary": 0, "excluded_country": 0, "excluded_title": 0,
             "excluded_agency": 0, "excluded_experience": 0, "excluded_size": 0}
    if not settings:
        return stats
    conn = conn or get_connection()
    index = build_company_index(client_companies(settings))
    companies_only = settings.get("companies_only", True) and bool(index)
    countries = client_countries(settings)
    floor = settings.get("salary_min")
    hard = bool(settings.get("salary_hard_filter", True)) and bool(floor)
    exp_range = experience_range(settings)
    junior = is_junior(settings)
    try:
        min_staff = int(settings.get("min_employees") or 0)
    except (TypeError, ValueError):
        min_staff = 0
    sizes = company_sizes(settings) if min_staff else {}
    now = datetime.now(timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT url, title, company, site, strategy, salary, location, country, full_description, description, "
        "company_employees, fit_score FROM jobs "
        "WHERE apply_status IS NULL AND (score_reasoning IS NULL OR score_reasoning NOT LIKE ?)",
        (EXCLUDED_PREFIX + "%",),
    ).fetchall()
    for r in rows:
        stats["checked"] += 1
        company = r["company"] or (r["site"] if r["strategy"] == "workday_api" else None)
        reason = None
        country = job_country(r)
        if excluded_title(r["title"], settings):
            reason = f"role level or contract not wanted by the client ({r['title']})"
            stats["excluded_title"] += 1
        elif excludes_agencies(settings) and is_agency(company, settings.get("agencies")):
            reason = f"agency / consulting side, the client only wants in-house roles ({company})"
            stats["excluded_agency"] += 1
        elif countries and country and country not in countries:
            reason = f"country {country} is not one of the client's countries ({', '.join(countries)})"
            stats["excluded_country"] += 1
        elif companies_only and _company_rank(r, index, settings)[0] >= UNLISTED_RANK:
            reason = f"company not on the client's list ({company or 'unknown company'})"
            stats["excluded_company"] += 1
        # without a list of employers the whole group counts, and those of the built-in list are all large
        elif min_staff and not (asks_size(settings) and match_company(company, index)) and \
                (size_why := too_small(r, (match_company(company, index) or (0, None))[1], sizes, min_staff)):
            reason = size_why
            stats["excluded_size"] += 1
        # a first job: once the AI has read a posting, its view of the years asked for stands
        elif not (junior and r["fit_score"]) and \
                (exp_why := experience_mismatch(r["full_description"] or r["description"], exp_range)):
            reason = exp_why
            stats["excluded_experience"] += 1
        elif hard:
            posted = _posted_top(r, settings)
            if posted and posted[1] < float(floor):
                reason = (f"posted salary {posted[0]} (about {int(posted[1]):,} EUR) is below the client's "
                          f"minimum {int(float(floor)):,} EUR")
                stats["excluded_salary"] += 1
        if reason:
            conn.execute(
                "UPDATE jobs SET fit_score = 1, score_reasoning = ?, scored_at = ?, priority_rank = NULL "
                "WHERE url = ?",
                (f"{EXCLUDED_PREFIX}: {reason}", now, r["url"]),
            )
    conn.commit()
    if any(v for k, v in stats.items() if k != "checked"):
        log.info("Client rules: %d checked, %d excluded (company), %d excluded (salary), %d excluded (country), "
                 "%d excluded (internship / junior title), %d excluded (agency side), %d excluded (experience), "
                 "%d excluded (company size)", stats["checked"], stats["excluded_company"], stats["excluded_salary"],
                 stats["excluded_country"], stats["excluded_title"], stats["excluded_agency"],
                 stats["excluded_experience"], stats["excluded_size"])
    return stats


# Priority components: their value range (the key is a mixed-radix number in the configured order)
_WIDTH = {"company": 1000, "location": 100, "country": 100, "salary": 100, "fit": 100}
DEFAULT_PRIORITY = ["company", "location", "salary", "fit"]


def priority_order(settings: dict) -> list[str]:
    order = [str(x).strip().lower() for x in settings.get("priority") or DEFAULT_PRIORITY]
    order = [x for x in dict.fromkeys(order) if x in _WIDTH]
    if "fit" not in order:
        order.append("fit")
    return order


def compute_priority(conn=None, cfg: dict | None = None) -> int:
    """Write jobs.priority_rank (lower = apply first). Returns the number of ranked jobs."""
    settings = client_settings(cfg)
    if not settings:
        return 0
    conn = conn or get_connection()
    index = build_company_index(client_companies(settings))
    locations = [str(x) for x in settings.get("locations") or []]
    countries = client_countries(settings)
    order = priority_order(settings)
    rows = conn.execute(
        "SELECT url, title, company, site, strategy, salary, location, country, fit_score, application_url FROM jobs "
        "WHERE apply_status IS NULL AND (score_reasoning IS NULL OR score_reasoning NOT LIKE ?)",
        (EXCLUDED_PREFIX + "%",),
    ).fetchall()
    for r in rows:
        fit = r["fit_score"] if r["fit_score"] is not None else 0
        country = job_country(r)
        values = {
            "company": _company_rank(r, index, settings)[0],
            "location": min(_location_index(r["location"], locations), UNKNOWN_LOCATION),
            "country": countries.index(country) if country in countries else UNKNOWN_LOCATION,
            "salary": _salary_bucket(r["salary"], settings),
            "fit": 10 - max(0, min(10, fit)),
        }
        key = 0
        for part in order:
            key = key * _WIDTH[part] + values[part]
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


def explain_priority(rank: int | None, cfg: dict | None = None) -> str:
    """Readable form of a priority_rank, in the client's priority order."""
    if rank is None:
        return "-"
    try:
        settings = client_settings(cfg) or {}
    except Exception:
        settings = {}
    order = priority_order(settings)
    board = rank >= BOARD_ONLY_PENALTY
    rest = rank % BOARD_ONLY_PENALTY
    values = {}
    for part in reversed(order):
        rest, values[part] = divmod(rest, _WIDTH[part])
    countries = client_countries(settings)
    text = {
        "company": lambda v: f"company rank {v if v < UNLISTED_RANK else 'unlisted'}",
        "location": lambda v: f"location #{v + 1 if v < UNKNOWN_LOCATION else '?'}",
        "country": lambda v: f"country {countries[v] if v < len(countries) else '?'}",
        "salary": lambda v: f"salary {['in range', 'not posted', 'below'][v] if v < 3 else '?'}",
        "fit": lambda v: f"fit {10 - v}",
    }
    return (" · ".join(text[p](values[p]) for p in order)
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
