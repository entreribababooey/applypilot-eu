"""Employers' own career sites, for client mode.

Two uses:
- find one known role on the employer's site, so that a job list does not depend on LinkedIn or
  Indeed answering (client_export.py);
- search the listed employers directly, as a discovery source next to the job boards.

Where a site is comes from the postings already in the database (their application links name the
site) and from data/workday_sites.csv. That file holds candidates: an address is used only when the
site answers, and what works or not is remembered in careers_sites.json in the client's folder.
Workday sites are read here through the JSON their own pages use; Phenom, SuccessFactors, Eightfold and
Oracle in career_systems.py (data/career_sites.csv).
"""

import csv
import hashlib
import json
import logging
import re
import sqlite3
import urllib.error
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
from applypilot.discovery import career_systems as systems
from applypilot.discovery import workday
from applypilot.discovery.pace import Pace, SlowDown

log = logging.getLogger(__name__)

SITES_CSV = Path(__file__).resolve().parent.parent / "data" / "workday_sites.csv"
OTHERS_CSV = SITES_CSV.with_name("career_sites.csv")
RETRY_BAD_AFTER_DAYS = 14
RESULTS_PER_SEARCH = 20
PAGES_PER_SEARCH = 4            # the next page is read only while titles still fit
SEARCH_AGAIN_HOURS = 12         # a run that was cut short goes on with the employers it had not reached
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

    def __init__(self, conn: sqlite3.Connection, index: list, seeds: Path | None = SITES_CSV,
                 others: Path | None = OTHERS_CSV) -> None:
        self.index = index
        self.workday: dict[str, list[dict]] = {}
        self.others: dict[str, list[dict]] = {}     # Phenom, SuccessFactors, Eightfold
        self.pages: dict[str, list[str]] = {}
        self.refused: set[str] = set()          # sites that refused in this run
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
        if seeds and others and Path(others).exists():
            with open(others, encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    self._add_other(self.name(r["company"]), systems.parse_site(r["url"], r["system"]), listed=True)
        PACE.gap = max(PACE.gap, self.last_gap())       # start at the speed the last run ended with

    def name(self, company: str | None) -> str | None:
        m = match_company(company, self.index)
        return m[1] if m else None

    def _add(self, company: str, link: str) -> None:
        site, page, other = parse_workday(link), search_page(link), systems.parse_site(link)
        name = self.name(company) if (site or page or other) else None
        if not name:
            return
        self._add_other(name, other)
        if site and all(_key(s) != _key(site) for s in self.workday.setdefault(name, [])):
            self.workday[name].append({**site, "name": name})
        if page and page not in self.pages.setdefault(name, []):
            self.pages[name].append(page)

    def _add_other(self, name: str | None, site: dict | None, listed: bool = False) -> None:
        """One site per host, preferably in English and with the domain that Eightfold asks for. An Oracle host
        has several sites (students, one country...): the one of career_sites.csv (`listed`) counts."""
        if not name or not site:
            return
        known = self.others.setdefault(name, [])
        same = next((s for s in known if s["base_url"] == site["base_url"] and s["kind"] == site["kind"]), None)
        if same is None:
            known.append({**site, "name": name})
        elif (site["site_id"].endswith("/en") and not same["site_id"].endswith("/en")) or \
                (site.get("domain") and not same.get("domain")) or (listed and site["kind"] == systems.ORACLE):
            same.update(site)

    def not_on_workday(self) -> list[dict]:
        """The other systems' sites, except those that only show what the employer has on Workday.
        Oracle replaces Workday instead: an employer with both has moved, and old links still name Workday."""
        return [s for name, ss in self.others.items() for s in ss if self.usable(s) and
                (s["kind"] == systems.ORACLE or not any(self.usable(w) for w in self.workday.get(name, [])))]

    def usable(self, site: dict) -> bool:
        s = self._state.get(_key(site))
        return not (s and not s["ok"] and
                    datetime.now(timezone.utc) - datetime.fromisoformat(s["at"]) < timedelta(days=RETRY_BAD_AFTER_DAYS))

    def note(self, site: dict, ok: bool) -> None:
        self._state[_key(site)] = {**self._state.get(_key(site), {}), "ok": ok, "company": site["name"],
                                   "at": datetime.now(timezone.utc).isoformat()}

    def done(self, site: dict, sign: str) -> bool:
        s = self._state.get(_key(site)) or {}
        return s.get("sign") == sign and \
            datetime.now(timezone.utc) - datetime.fromisoformat(s["searched"]) < timedelta(hours=SEARCH_AGAIN_HOURS)

    def mark(self, site: dict, sign: str) -> None:
        self._state.setdefault(_key(site), {"ok": True, "company": site["name"],
                                            "at": datetime.now(timezone.utc).isoformat()}).update(
            sign=sign, searched=datetime.now(timezone.utc).isoformat())

    def last_gap(self) -> float:
        """Seconds between two requests at the end of the last run, when that was today."""
        s = self._state.get("_pace") or {}
        recent = s and datetime.now(timezone.utc) - datetime.fromisoformat(s["at"]) < timedelta(hours=24)
        return float(s["gap"]) if recent else 0.0

    def save(self) -> None:
        self._state["_pace"] = {"gap": round(PACE.gap, 1), "at": datetime.now(timezone.utc).isoformat()}
        self._state_path.write_text(json.dumps(self._state, indent=1, ensure_ascii=False), encoding="utf-8")


# ── Workday ──────────────────────────────────────────────────────────────────

PACE = Pace()            # for all Workday sites together: they share servers


def _search(sites: Sites, site: dict, text: str, facets: dict | None = None, offset: int = 0) -> dict | None:
    """One search on a Workday site; None when the site does not answer. Wrong addresses are remembered."""
    try:
        data = PACE.call(workday.workday_search, site, text, limit=RESULTS_PER_SEARCH, offset=offset, facets=facets)
    except SlowDown:
        sites.refused.add(_key(site))
        raise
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
    return PACE.call(workday.workday_detail, site, path).get("jobPostingInfo") or {}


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


def _read_other(sites: Sites, site: dict, ask):
    """What a Phenom, SuccessFactors or Eightfold site answers; None when it does not, with the reason logged."""
    where = f"{site['name']} ({systems.LABELS[site['kind']]})"
    try:
        out = ask()
    except SlowDown:
        sites.refused.add(_key(site))
        log.warning("%s: refuses for now, too many requests", where)
        return None
    except systems.NotAllowed as e:
        sites.note(site, False)
        log.info("%s: left out, %s", where, e)
        return None
    except systems.Unreadable as e:
        sites.note(site, False)
        log.info("%s: not readable: %s", where, e)
        return None
    except urllib.error.HTTPError as e:
        if e.code in (400, 401, 403, 404, 405, 410, 422):
            sites.note(site, False)
        log.info("%s: does not answer programs (HTTP %s)", where, e.code)
        return None
    except Exception as e:
        log.warning("%s: career site not reached: %s", where, e)
        return None
    sites.note(site, True)
    return out


def find_role(sites: Sites, company: str, title: str, location: str | None, checker=None) -> dict:
    """Look one role up on the employer's own site.

    {"status": "live", "link", "text"} when it is there, {"status": "absent"} when a site that works
    does not list it, {"status": "unknown"} when no site is known or none answered."""
    name = sites.name(company)
    answered = False
    want = title_key(title)
    for site in sites.workday.get(name, []) if name else []:
        if not sites.usable(site) or PACE.blocked or _key(site) in sites.refused:
            continue                                      # the job boards are asked instead
        try:
            data = _search(sites, site, title)
        except SlowDown:
            log.warning("%s: career site refuses for now, looking elsewhere", name)
            continue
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
                answered = False                          # it is listed, so never report it as absent
                break
            if info.get("canApply") is False or not _same_place(location, _places(info) or p.get("locationsText") or ""):
                continue
            return {"status": "live", "link": public_url(site, p["externalPath"], info),
                    "text": workday.strip_html(info.get("jobDescription") or "")}
    for site in sites.others.get(name, []) if name else []:
        if not sites.usable(site) or _key(site) in sites.refused:
            continue
        rows = _read_other(sites, site, lambda: systems.listing(site, title, [], pages=1))  # noqa: B023
        if rows is None:
            continue
        answered = True
        for r in rows:
            if title_key(r["title"]) == want and _same_place(location, " | ".join(r["places"])):
                return {"status": "candidate", "links": (r.get("links") or [r["url"]])[:2]}
    if checker is not None and not answered:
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
# Added later: not part of the note "searched today", so that sites searched before are not searched again
_LATER_TERMS = ("consumer experience", "consumer engagement", "digital experience")
_MARKETING_FIELDS = {"growth", "martech", "demand generation", "lead generation", "acquisition growth"}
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
        terms |= {*_MARKETING_TERMS, *_LATER_TERMS}
    return terms | {_fold(x) for x in extra or [] if _fold(x)}


def in_field(title: str, terms: set[str]) -> bool:
    text = f" {_fold(title)} "
    return any(f" {t} " in text for t in terms)


def short_queries(queries: list[str]) -> list[str]:
    """One search per field instead of one per title: "VP Marketing" and "Global Marketing Director" are the same
    search for a career site, and the level is judged on the results."""
    out, seen = [], set()
    for q in queries:
        core = " ".join(w for w in _fold(q).split() if w not in _LEVEL_WORDS)
        if core and core not in seen:
            seen.add(core)
            out.append(q)
    if "marketing" in seen:
        out.append("Head of Omnichannel CRM Customer Engagement")
    return out


def site_searches(searches: list[str]) -> list[str]:
    """What is typed on a career site. Sites allow few requests, and a posting for growth, martech, CRM or digital
    marketing speaks of marketing in its text: one wide search, filtered by title, replaces the narrow ones."""
    cores = [" ".join(w for w in _fold(q).split() if w not in _LEVEL_WORDS) for q in searches]
    if "marketing" not in cores:
        return searches
    rest = [q for q, c in zip(searches, cores)
            if "marketing" not in c.split() and c not in _MARKETING_FIELDS and "omnichannel" not in c.split()]
    return ["marketing", "omnichannel", *rest]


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


def search_employer(sites: Sites, site: dict, queries: list[str], terms: set[str], settings: dict,
                    known: set[str]) -> tuple[list[dict], bool]:
    """New postings of one employer that fit the client's field, level and countries, with full text,
    and whether every search was answered."""
    countries = client_countries(settings)
    found: dict[str, dict] = {}
    facets: dict | None = None
    complete = True
    for i, q in enumerate(queries):
        pause.wait_if_paused("discover")
        data, by_country = _search(sites, site, q, facets), bool(facets)
        if data and i == 0 and countries:
            facets = country_facets(data, countries)
            if facets is not None and not any(facets.values()):
                break                                 # the employer has no opening in the client's countries
            if facets and (data.get("total") or 0) > RESULTS_PER_SEARCH:      # otherwise everything is here already
                data, by_country = _search(sites, site, q, facets), True
        total = (data or {}).get("total") or 0        # only the first page tells the total
        for page in range(PAGES_PER_SEARCH):
            if page:
                data = _search(sites, site, q, facets if by_country else None, offset=page * RESULTS_PER_SEARCH)
            if data is None:
                complete = False
                break
            fits = 0
            for p in data.get("jobPostings") or []:
                path, title = p.get("externalPath"), p.get("title") or ""
                if not path or not in_field(title, terms):
                    continue
                fits += 1
                place = detect_country(p.get("locationsText"))
                if path in found or excluded_title(title, settings) or \
                        (countries and not by_country and place and place not in countries):
                    continue
                found[path] = p
            if not fits or total <= (page + 1) * RESULTS_PER_SEARCH:
                break
        if not complete:
            break
    out = []
    for path, p in found.items():
        if any(path in k and k.startswith(site["base_url"]) for k in known):       # with or without /en-US/
            continue
        try:
            info = _detail(site, path)
        except SlowDown:
            raise
        except Exception as e:
            log.warning("%s: posting not read: %s", site["name"], e)
            complete = False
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
    return out, complete


def search_other(sites: Sites, site: dict, queries: list[str], terms: set[str], settings: dict,
                 known: set[str]) -> tuple[list[dict], bool]:
    """search_employer for a site that is not on Workday."""
    countries = client_countries(settings)
    found: dict[str, dict] = {}
    for q in queries:
        pause.wait_if_paused("discover")
        rows = _read_other(sites, site, lambda: systems.listing(site, q, countries, lambda t: in_field(t, terms)))  # noqa: B023
        if rows is None:
            return [], False
        for r in rows:
            if in_field(r["title"], terms) and not excluded_title(r["title"], settings):
                found.setdefault(r["ref"], r)
    out, complete = [], True
    for r in found.values():
        place = next((x for x in r["places"] if systems.country_of(x) in countries), None) if countries else \
            (r["places"] or [""])[0]
        if place is None:
            continue
        apply_path = urlparse(r.get("apply") or "").path.removesuffix("/apply")
        if any((k.startswith(site["base_url"]) and re.search(rf"/{re.escape(r['ref'])}(?:/|$|\?)", k)) or
               ("/job/" in apply_path and apply_path in k) for k in known):
            continue
        try:
            text = systems.full_text(site, r)
        except SlowDown:
            sites.refused.add(_key(site))
            log.warning("%s: refuses for now, too many requests", site["name"])
            complete = False
            break
        except Exception as e:
            if isinstance(e, urllib.error.HTTPError) and e.code in (404, 410):
                continue                          # closed in the meantime
            log.info("%s: no description for %s (%s); `enrich` will read the page", site["name"], r["title"], e)
            text = ""
        out.append({"url": r["url"], "title": r["title"], "company": site["name"], "country": systems.country_of(place),
                    "location": place, "description": text})
    return out, complete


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


def run_careers_discovery(conn: sqlite3.Connection | None = None) -> dict:
    """Search every career site known for the client's companies, one after the other. Returns counts."""
    cfg = config.load_search_config()
    settings = client_settings(cfg) or {}
    conn = conn or get_connection()
    sites = Sites(conn, build_company_index(client_companies(settings)))
    french = [q for q in cfg.get("queries") or [] if q.get("markets")]
    queries = [q["query"] for q in cfg.get("queries") or [] if q not in french] or [q["query"] for q in french]
    terms = title_terms(queries, settings.get("title_words"))
    searches = short_queries(queries)
    known = {r[0] for r in conn.execute("SELECT url FROM jobs UNION SELECT application_url FROM jobs") if r[0]}
    def wanted(site: dict) -> bool:
        return sites.usable(site) and not (excludes_agencies(settings) and is_agency(site["name"], settings.get("agencies")))

    every = [s for ss in sites.workday.values() for s in ss if wanted(s)]
    others = [s for s in sites.not_on_workday() if wanted(s)]
    # the same searches done a few hours ago are not repeated: a second run continues the first
    signed = [searches, sorted(terms - set(_LATER_TERMS)), client_countries(settings)]
    sign = hashlib.sha1(json.dumps(signed).encode()).hexdigest()[:12]
    todo = [s for s in every if not sites.done(s, sign)]
    others_todo = [s for s in others if not sites.done(s, sign)]
    stats = {"sites": len(every) + len(others), "found": 0, "new": 0, "bad": 0, "left": 0}
    if not searches:
        return stats
    typed = site_searches(searches)

    def finish(site: dict, jobs: list[dict], complete: bool, to_go: int) -> None:
        nonlocal known
        new = store(conn, jobs)
        known |= {j["url"] for j in jobs}
        stats["found"] += len(jobs)
        stats["new"] += new
        if jobs or complete:
            log.info("%s: %s (%d to go)", site["name"], f"{new} new matching postings" if new else "nothing new", to_go)
        if complete:
            sites.mark(site, sign)
        sites.save()

    if others_todo:
        log.info("Career sites not on Workday: %d employers to search%s", len(others_todo),
                 f" ({len(others) - len(others_todo)} done in the last {SEARCH_AGAIN_HOURS} hours)"
                 if len(others_todo) < len(others) else "")
    for i, site in enumerate(others_todo, 1):
        try:
            jobs, complete = search_other(sites, site, typed, terms, settings, known)
        except Exception:
            log.exception("%s: career site search failed", site["name"])
            continue
        finish(site, jobs, complete, len(others_todo) - i)
        stats["left"] += not complete and sites.usable(site)

    log.info("Career sites on Workday: %d employers to search%s, one request every %.1f s, at least %d minutes", len(todo),
             f" ({len(every) - len(todo)} done in the last {SEARCH_AGAIN_HOURS} hours)" if len(todo) < len(every) else "",
             PACE.gap, max(1, round(len(todo) * (len(typed) + 1) * PACE.gap / 60)))
    queue, again = [(site, False) for site in todo], []
    while queue:
        site, second = queue.pop(0)
        try:
            jobs, complete = search_employer(sites, site, typed, terms, settings, known)
        except SlowDown:
            again.append(site)
            if PACE.blocked:
                break
            log.warning("%s: refuses for now%s", site["name"], "" if second else ", tried again at the end")
        except Exception:
            log.exception("%s: career site search failed", site["name"])
        else:
            finish(site, jobs, complete, len(queue) + len(again))
        if not queue and again and not second:
            queue, again = [(x, True) for x in again], []
    stats["left"] += len(queue) + len(again)
    stats["bad"] = sum(1 for s in every + others if not sites.usable(s))
    sites.save()
    log.info("Career sites done: %d new postings; %d of %d addresses did not work and are left out from now on",
             stats["new"], stats["bad"], stats["sites"])
    if stats["left"]:
        log.warning("%d employers refused or were not reached. Run the same command again in an hour or two: "
                    "it goes on with those and skips the ones already searched.", stats["left"])
    return stats
