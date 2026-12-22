"""Employers' own career sites, for client mode.

Two uses:
- find one known role on the employer's site, so that a job list does not depend on LinkedIn or
  Indeed answering (client_export.py);
- search the listed employers directly, as a discovery source next to the job boards.

Where a site is comes from the postings already in the database (their application links name the
site) and from data/workday_sites.csv. That file holds candidates: an address is used only when the
site answers, and what works or not is remembered in careers_sites.json in the client's folder.
Workday sites are read through the JSON their own pages use; Phenom and SuccessFactors sites through
their public search page in the browser.
"""

import csv
import json
import logging
import re
import sqlite3
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus, urlparse

from applypilot import config, pause
from applypilot.apply.duplicates import title_key
from applypilot.client import (
    _fold, build_company_index, client_companies, client_countries, client_settings, detect_country, excluded_title,
    excludes_agencies, is_agency, match_company,
)
from applypilot.database import get_connection
from applypilot.discovery import workday

log = logging.getLogger(__name__)

SITES_CSV = Path(__file__).resolve().parent.parent / "data" / "workday_sites.csv"
RETRY_BAD_AFTER_DAYS = 14
RESULTS_PER_SEARCH = 20
_LOCALE = re.compile(r"^[a-z]{2}-[A-Za-z]{2}$")
# Words of a search that say nothing about the field ("Global Marketing Director" -> marketing)
_LEVEL_WORDS = set("head of global director directeur directrice vp vice president senior manager lead leader chief "
                   "officer des de du la le les et and the for responsable regional international europe emea "
                   "group operations account based transformational transformation executive".split())


# ── where the sites are ──────────────────────────────────────────────────────

def parse_workday(url: str | None) -> dict | None:
    """{base_url, tenant, site_id} from any address on a Workday career site."""
    p = urlparse(str(url or ""))
    host = (p.hostname or "").lower()
    parts = [x for x in p.path.split("/") if x]
    m = re.fullmatch(r"([a-z0-9_-]+)\.wd\d+\.myworkdayjobs(?:-impl)?\.com", host)
    if m:
        if parts and _LOCALE.match(parts[0]):
            parts = parts[1:]
        if not parts or parts[0] in ("wday", "job"):
            return None
        return {"base_url": f"https://{host}", "tenant": m.group(1), "site_id": parts[0]}
    if re.fullmatch(r"wd\d+\.myworkdaysite\.com", host) and "recruiting" in parts:
        rest = parts[parts.index("recruiting") + 1:]
        if len(rest) >= 2:
            return {"base_url": f"https://{host}", "tenant": rest[0], "site_id": rest[1],
                    "public": f"https://{host}/recruiting/{rest[0]}/{rest[1]}"}
    return None


def search_page(url: str | None) -> str | None:
    """Address of the employer's own search page ("{q}" = the words), from one of its posting links."""
    p = urlparse(str(url or ""))
    if not p.scheme.startswith("http") or not p.hostname:
        return None
    m = re.match(r"^/([a-z]{2,10}(?:-[a-z]{2,10})?)/([a-z]{2}(?:-[a-z]{2})?)/job/", p.path, re.I)
    if m:                                                            # Phenom: /global/en/job/123/Title
        return f"{p.scheme}://{p.netloc}/{m.group(1)}/{m.group(2)}/search-results?keywords={{q}}"
    if re.match(r"^/job/[^/]+/\d+/?$", p.path):                      # SuccessFactors: /job/Basel-Title/123/
        return f"{p.scheme}://{p.netloc}/search/?q={{q}}"
    return None


def _key(site: dict) -> str:
    return f"{site['base_url']}/{site['site_id']}".lower()


class Sites:
    """Career sites per employer (canonical name of the client's list)."""

    def __init__(self, conn: sqlite3.Connection, index: list, seeds: Path | None = SITES_CSV) -> None:
        self.index = index
        self.workday: dict[str, list[dict]] = {}
        self.pages: dict[str, list[str]] = {}
        self._state_path = config.APP_DIR / "careers_sites.json"
        try:
            self._state = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._state = {}
        from applypilot.client_export import board_name
        rows = conn.execute("SELECT DISTINCT company, application_url, url FROM jobs WHERE company IS NOT NULL").fetchall()
        for company, app, url in rows:
            for link in (app, url):
                if link and not board_name(link):
                    self._add(company, link)
        if seeds and Path(seeds).exists():
            with open(seeds, encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    self._add(r["company"], r["url"])

    def name(self, company: str | None) -> str | None:
        m = match_company(company, self.index)
        return m[1] if m else None

    def _add(self, company: str, link: str) -> None:
        site, page = parse_workday(link), search_page(link)
        name = self.name(company) if (site or page) else None
        if not name:
            return
        if site and all(_key(s) != _key(site) for s in self.workday.setdefault(name, [])):
            self.workday[name].append({**site, "name": name})
        if page and page not in self.pages.setdefault(name, []):
            self.pages[name].append(page)

    def usable(self, site: dict) -> bool:
        s = self._state.get(_key(site))
        return not (s and not s["ok"] and
                    datetime.now(timezone.utc) - datetime.fromisoformat(s["at"]) < timedelta(days=RETRY_BAD_AFTER_DAYS))

    def note(self, site: dict, ok: bool) -> None:
        self._state[_key(site)] = {"ok": ok, "at": datetime.now(timezone.utc).isoformat(), "company": site["name"]}

    def save(self) -> None:
        self._state_path.write_text(json.dumps(self._state, indent=1, ensure_ascii=False), encoding="utf-8")


# ── Workday ──────────────────────────────────────────────────────────────────

def _search(sites: Sites, site: dict, text: str, facets: dict | None = None) -> dict | None:
    """One search on a Workday site; None when the site does not answer. Wrong addresses are remembered."""
    try:
        data = workday.workday_search(site, text, limit=RESULTS_PER_SEARCH, facets=facets)
    except urllib.error.HTTPError as e:
        if e.code in (400, 404, 410, 422) and not facets:
            sites.note(site, False)
            log.info("%s: no career site at %s (HTTP %s)", site["name"], _key(site), e.code)
        else:
            log.warning("%s: career site refused the search (HTTP %s)", site["name"], e.code)
        return None
    except Exception as e:
        log.warning("%s: career site not reached: %s", site["name"], e)
        return None
    sites.note(site, True)
    return data


def _detail(site: dict, path: str) -> dict:
    return workday.workday_detail(site, path).get("jobPostingInfo") or {}


def public_url(site: dict, path: str, info: dict | None = None) -> str:
    return (info or {}).get("externalUrl") or f"{site.get('public') or site['base_url'] + '/' + site['site_id']}{path}"


def _places(info: dict) -> str:
    country = info.get("country")
    parts = [info.get("location"), *(info.get("additionalLocations") or []),
             country.get("descriptor") if isinstance(country, dict) else country]
    return " | ".join(str(x) for x in parts if x)


def _same_place(wanted: str | None, places: str) -> bool:
    """The city of the posting is among the places, or, without a city, its country."""
    city = _fold(str(wanted or "").split(",")[0])
    if not city:
        return True
    if f" {city} " in f" {_fold(places)} ":
        return True
    country = detect_country(wanted)
    others = [detect_country(p) for p in places.split("|")]
    return bool(country) and city == _fold(country) and country in others


def find_role(sites: Sites, company: str, title: str, location: str | None, checker=None) -> dict:
    """Look one role up on the employer's own site.

    {"status": "live", "link", "text"} when it is there, {"status": "absent"} when a site that works
    does not list it, {"status": "unknown"} when no site is known or none answered."""
    name = sites.name(company)
    answered = False
    want = title_key(title)
    for site in sites.workday.get(name, []) if name else []:
        if not sites.usable(site):
            continue
        data = _search(sites, site, title)
        if data is None:
            continue
        answered = True
        for p in data.get("jobPostings") or []:
            if title_key(p.get("title")) != want or not p.get("externalPath"):
                continue
            try:
                info = _detail(site, p["externalPath"])
            except Exception as e:
                log.warning("%s: posting not read: %s", name, e)
                continue
            if info.get("canApply") is False or not _same_place(location, _places(info) or p.get("locationsText") or ""):
                continue
            return {"status": "live", "link": public_url(site, p["externalPath"], info),
                    "text": workday.strip_html(info.get("jobDescription") or "")}
    if checker is not None:
        for page in (sites.pages.get(name) or [])[:2] if name else []:
            got = checker.search(page.replace("{q}", quote_plus(title)), title)
            if got is None:
                continue
            answered = True
            if got:
                return {"status": "candidate", "links": got[:3]}
    return {"status": "absent" if answered else "unknown"}


# ── discovery ────────────────────────────────────────────────────────────────

# Marketing roles whose title does not say "marketing"
_MARKETING_TERMS = ("omnichannel", "crm", "brand", "ecommerce", "e commerce", "loyalty", "campaign", "campaigns",
                    "customer engagement", "customer experience", "customer communications", "customer lifecycle",
                    "customer journey", "customer retention", "customer acquisition", "client engagement", "communications")
# Words that name the field only together ("demand planning" and "power generation" are other jobs)
_PAIRS = ("demand generation", "lead generation")


def title_terms(queries: list[str], extra: list[str] | None = None) -> set[str]:
    """Words and phrases that name the client's field; a title must hold one of them.
    `extra`: client.title_words of searches.yaml."""
    terms: set[str] = set()
    for q in queries:
        text = f" {_fold(q)} "
        for pair in _PAIRS:
            if f" {pair} " in text:
                terms.add(pair)
                text = text.replace(f" {pair} ", " ")
        terms |= {w for w in text.split() if len(w) > 2 and w not in _LEVEL_WORDS}
    if "marketing" in terms:
        terms |= set(_MARKETING_TERMS)
    return terms | {_fold(x) for x in extra or [] if _fold(x)}


def in_field(title: str, terms: set[str]) -> bool:
    text = f" {_fold(title)} "
    return any(f" {t} " in text for t in terms)


def country_facets(data: dict, countries: list[str]) -> dict | None:
    """Workday's own filter values for the client's countries, read from a search answer."""
    def walk(facets):
        for f in facets or []:
            values = f.get("values") or []
            if any("facetParameter" in v for v in values):
                yield from walk(values)
            elif "country" in f"{f.get('facetParameter', '')} {f.get('descriptor', '')}".lower():
                yield f
    for f in walk(data.get("facets")):
        ids = [v["id"] for v in f["values"] if v.get("id") and detect_country(v.get("descriptor")) in countries]
        return {f["facetParameter"]: ids}
    return None


def search_employer(sites: Sites, site: dict, queries: list[str], settings: dict, known: set[str]) -> list[dict]:
    """New postings of one employer that fit the client's field, level and countries, with full text."""
    countries = client_countries(settings)
    terms = title_terms(queries, settings.get("title_words"))
    found: dict[str, dict] = {}
    facets: dict | None = None
    for i, q in enumerate(queries):
        pause.wait_if_paused("discover")
        data = _search(sites, site, q, facets)
        if data is None:
            break
        if i == 0 and countries:
            facets = country_facets(data, countries)
            if facets is not None and not any(facets.values()):
                break                                 # the employer has no opening in the client's countries
            if facets:
                data = _search(sites, site, q, facets) or {}
        for p in data.get("jobPostings") or []:
            path, title = p.get("externalPath"), p.get("title") or ""
            if not path or path in found or excluded_title(title, settings) or not in_field(title, terms):
                continue
            place = detect_country(p.get("locationsText"))
            if countries and facets is None and place and place not in countries:
                continue
            found[path] = p
        time.sleep(0.5)
    out = []
    for path, p in found.items():
        if public_url(site, path) in known or any(path in k for k in known):
            continue
        try:
            info = _detail(site, path)
        except Exception as e:
            log.warning("%s: posting not read: %s", site["name"], e)
            continue
        if info.get("canApply") is False:
            continue
        places = _places(info)
        hits = [c for c in (detect_country(x) for x in places.split("|")) if c]
        country = next((c for c in countries if c in hits), hits[0] if hits else None)
        if countries and country and country not in countries:
            continue
        named = [str(x) for x in [info.get("location"), *(info.get("additionalLocations") or [])] if x]
        place = next((x for x in named if country and detect_country(x) == country),
                     named[0] if named else p.get("locationsText") or "")
        if country and detect_country(place) != country:
            place = f"{place}, {country}".strip(", ")
        out.append({"url": public_url(site, path, info), "title": info.get("title") or p.get("title"),
                    "company": site["name"], "country": country, "location": place,
                    "description": workday.strip_html(info.get("jobDescription") or "")})
        time.sleep(0.3)
    return out


def store(conn: sqlite3.Connection, jobs: list[dict]) -> int:
    now = datetime.now(timezone.utc).isoformat()
    new = 0
    for j in jobs:
        text = j["description"]
        full = text if len(text) > 200 else None
        cur = conn.execute(
            "INSERT OR IGNORE INTO jobs (url, title, description, location, country, site, company, strategy, "
            "discovered_at, full_description, application_url, detail_scraped_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'workday_api', ?, ?, ?, ?)",
            (j["url"], j["title"], text[:500], j["location"], j["country"], j["company"], j["company"], now, full,
             j["url"], now if full else None))
        new += cur.rowcount
    conn.commit()
    return new


def run_careers_discovery(workers: int = 4, conn: sqlite3.Connection | None = None) -> dict:
    """Search every career site known for the client's companies. Returns counts."""
    cfg = config.load_search_config()
    settings = client_settings(cfg) or {}
    conn = conn or get_connection()
    sites = Sites(conn, build_company_index(client_companies(settings)))
    french = [q for q in cfg.get("queries") or [] if q.get("markets")]
    queries = [q["query"] for q in cfg.get("queries") or [] if q not in french] or [q["query"] for q in french]
    known = {r[0] for r in conn.execute("SELECT url FROM jobs UNION SELECT application_url FROM jobs") if r[0]}
    todo = [s for name, ss in sites.workday.items() for s in ss if sites.usable(s)
            and not (excludes_agencies(settings) and is_agency(name, settings.get("agencies")))]
    log.info("Career sites: %d employers x %d searches", len({s['name'] for s in todo}), len(queries))
    stats = {"sites": len(todo), "found": 0, "new": 0, "bad": 0}
    if not queries:
        return stats

    def one(site: dict) -> list[dict]:
        try:
            return search_employer(sites, site, queries, settings, known)
        except Exception:
            log.exception("%s: career site search failed", site["name"])
            return []

    with ThreadPoolExecutor(max_workers=max(1, min(workers, 4))) as pool:     # each site gets one request at a time
        for site, jobs in zip(todo, pool.map(one, todo)):
            new = store(conn, jobs)
            stats["found"] += len(jobs)
            stats["new"] += new
            if jobs:
                log.info("%s: %d matching postings, %d new", site["name"], len(jobs), new)
    stats["bad"] = sum(1 for s in todo if not sites.usable(s))
    sites.save()
    log.info("Career sites done: %d new postings; %d of %d addresses did not work and are left out from now on",
             stats["new"], stats["bad"], stats["sites"])
    return stats
