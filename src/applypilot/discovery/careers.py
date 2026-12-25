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
import queue
import re
import sqlite3
import threading
import time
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
PATIENCE_MINUTES = 10           # a data centre that has not finished one employer for so long is left for another run
REFUSED_MINUTES = 20            # and one that refuses requests is not searched longer than this in all
REST_HOURS = 3                  # a Workday data centre that kept refusing is left alone that long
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


def _shared_path() -> Path:
    from applypilot.client_setup import CLIENTS_ROOT
    return CLIENTS_ROOT / "workday_centres.json"


def _shared() -> dict:
    """Speed and rest of the Workday data centres, as noted by the runs of all data folders on this computer."""
    try:
        state = json.loads(_shared_path().read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _share(state: dict) -> None:
    path = _shared_path()
    if not path.parent.is_dir():
        return                                       # no clients: there is only one data folder
    out = _shared()
    for note in ("_rest", "_pace"):
        mine = {c: v for c, v in (state.get(note) or {}).items() if isinstance(v, dict)}
        theirs = out.get(note) or {}
        out[note] = {**theirs, **{c: v for c, v in mine.items() if v["at"] >= (theirs.get(c) or {}).get("at", "")}}
    try:
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(out, indent=1), encoding="utf-8")
        temp.replace(path)
    except OSError as e:
        log.debug("Workday speeds not shared: %s", e)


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
        return [s for ss in self.others.values() for s in ss if self.usable(s)]

    def on_workday(self) -> list[dict]:
        """Only employers without another site that has answered: Workday answers few requests, and the other site
        shows the same postings (Phenom) or has replaced it (Oracle)."""
        answered = {name for name, ss in self.others.items() if any((self._state.get(_key(s)) or {}).get("ok") for s in ss)}
        return [w for name, ws in self.workday.items() for w in ws if name not in answered and self.usable(w)]

    def usable(self, site: dict) -> bool:
        s = self._state.get(_key(site))
        if s and site.get("kind") and not s.get("why"):
            return True                             # noted by the version that misread robots.txt: ask again
        return not (s and not s["ok"] and
                    datetime.now(timezone.utc) - datetime.fromisoformat(s["at"]) < timedelta(days=RETRY_BAD_AFTER_DAYS))

    def note(self, site: dict, ok: bool, why: str = "") -> None:
        self._state[_key(site)] = {**self._state.get(_key(site), {}), "ok": ok, "company": site["name"], "why": why,
                                   "at": datetime.now(timezone.utc).isoformat()}

    def done(self, site: dict, sign: str) -> bool:
        s = self._state.get(_key(site)) or {}
        return s.get("sign") == sign and \
            datetime.now(timezone.utc) - datetime.fromisoformat(s["searched"]) < timedelta(hours=SEARCH_AGAIN_HOURS)

    def mark(self, site: dict, sign: str) -> None:
        self._state.setdefault(_key(site), {"ok": True, "company": site["name"],
                                            "at": datetime.now(timezone.utc).isoformat()}).update(
            sign=sign, searched=datetime.now(timezone.utc).isoformat())

    def recent(self, note: str, centre: str, hours: float) -> dict:
        """What was noted about a Workday data centre, here or in another data folder (the limit is on the
        connection, not on the client), unless it is older than that."""
        found = [s for state in (self._state, _shared()) if isinstance(s := (state.get(note) or {}).get(centre), dict)]
        s = max(found, key=lambda s: s["at"], default=None)
        ok = s and datetime.now(timezone.utc) - datetime.fromisoformat(s["at"]) < timedelta(hours=hours)
        return s if ok else {}

    def resting(self, site: dict) -> bool:
        return bool(self.recent("_rest", centre(site), REST_HOURS))

    def rest(self, name: str) -> None:
        self._state["_rest"] = {**(self._state.get("_rest") or {}), name: {"at": datetime.now(timezone.utc).isoformat()}}

    def save(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        old = {k: v for k, v in (self._state.get("_pace") or {}).items() if isinstance(v, dict)}
        self._state["_pace"] = {**old, **{c: {"gap": round(p.gap, 1), "at": now} for c, p in list(PACES.items())}}
        self._state_path.write_text(json.dumps(dict(self._state), indent=1, ensure_ascii=False), encoding="utf-8")
        _share(self._state)


# ── Workday ──────────────────────────────────────────────────────────────────

PACES: dict[str, Pace] = {}      # one per data centre: Workday counts the requests of all its sites there together


def centre(site: dict) -> str:
    """The Workday data centre ("wd3") in the site's address."""
    m = re.search(r"\b(wd\d+)\.myworkday", site["base_url"])
    return m.group(1) if m else site["base_url"]


def pace_for(sites: Sites, site: dict) -> Pace:
    c = centre(site)
    if c not in PACES:
        PACES[c] = Pace(base=10.0, slowest=60.0, waits=(60, 120), name=f"Workday {c}")
        PACES[c].gap = max(PACES[c].gap, sites.recent("_pace", c, 24).get("gap") or 0)     # the speed of the last run
    return PACES[c]


def _search(sites: Sites, site: dict, text: str, facets: dict | None = None, offset: int = 0) -> dict | None:
    """One search on a Workday site; None when the site does not answer. Wrong addresses are remembered."""
    try:
        data = pace_for(sites, site).call(workday.workday_search, site, text, limit=RESULTS_PER_SEARCH, offset=offset, facets=facets)
    except SlowDown:
        sites.refused.add(_key(site))
        raise
    except urllib.error.HTTPError as e:
        if e.code in (400, 404, 410, 422) and not facets:
            sites.note(site, False, f"HTTP {e.code}")
            log.info("%s: no career site at %s (HTTP %s)", site["name"], _key(site), e.code)
        else:
            log.warning("%s: career site refused the search (HTTP %s)", site["name"], e.code)
        return None
    except Exception as e:
        log.warning("%s: career site not reached: %s", site["name"], e)
        return None
    sites.note(site, True)
    return data


def _detail(sites: Sites, site: dict, path: str) -> dict:
    return pace_for(sites, site).call(workday.workday_detail, site, path).get("jobPostingInfo") or {}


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
        sites.note(site, False, str(e))
        log.info("%s: left out, %s", where, e)
        return None
    except systems.Unreadable as e:
        sites.note(site, False, str(e))
        log.info("%s: not readable: %s", where, e)
        return None
    except urllib.error.HTTPError as e:
        if e.code in (400, 401, 403, 404, 405, 410, 422):
            sites.note(site, False, f"HTTP {e.code}")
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
    for site in sites.workday.get(name, []) if name and not answered else []:   # the few requests of Workday last
        if not sites.usable(site) or sites.resting(site) or pace_for(sites, site).blocked or _key(site) in sites.refused:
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
                info = _detail(sites, site, p["externalPath"])
            except Exception as e:
                log.warning("%s: posting not read: %s", name, e)
                answered = False                          # it is listed, so never report it as absent
                break
            if info.get("canApply") is False or not _same_place(location, _places(info) or p.get("locationsText") or ""):
                continue
            return {"status": "live", "link": public_url(site, p["externalPath"], info),
                    "text": workday.strip_html(info.get("jobDescription") or "")}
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
    complete, all_read, site["read"] = True, False, 0
    for i, q in enumerate(queries):
        pause.wait_if_paused("discover")
        if q == "omnichannel" and all_read:           # every posting that speaks of marketing was read: no need
            continue
        data, by_country = _search(sites, site, q, facets), bool(facets)
        if data is not None and i == 0 and not data.get("total") and not data.get("jobPostings") and q == "marketing":
            sites.note(site, False, "finds nothing")  # a large employer without one posting: it has moved away
            log.info("%s: left out, its search on Workday finds nothing at all", site["name"])
            return [], False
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
            site["read"] += len(data.get("jobPostings") or [])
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
            all_read = q == "marketing" and total <= (page + 1) * RESULTS_PER_SEARCH
            if not fits or total <= (page + 1) * RESULTS_PER_SEARCH:
                break
        if not complete:
            break
    out = []
    for path, p in found.items():
        if any(path in k and k.startswith(site["base_url"]) for k in known):       # with or without /en-US/
            continue
        try:
            info = _detail(sites, site, path)
        except SlowDown:
            sites.refused.add(_key(site))             # keep what was read; the rest another time
            complete = False
            break
        except Exception as e:
            log.warning("%s: posting not read: %s", site["name"], e)
            complete = False
            continue
        if info.get("canApply") is False:
            continue
        places = _places(info)
        hits = [c for c in (detect_country(x) for x in places.split("|")) if c]
        country = next((c for c in countries if c in hits), hits[0] if hits else None)
        told = info.get("country")
        if countries and country not in countries and (country or told):      # also a country we have no name for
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
    site["read"] = 0
    for n, q in enumerate(queries):
        pause.wait_if_paused("discover")
        rows = _read_other(sites, site, lambda: systems.listing(site, q, countries, lambda t: in_field(t, terms)))  # noqa: B023
        if rows is None:
            return [], False
        if n == 0 and site.get("hits") == 0:          # a large employer without one posting: the wrong address
            sites.note(site, False, "finds nothing")
            log.info("%s (%s): left out, its search finds nothing at all", site["name"], systems.LABELS[site["kind"]])
            return [], False
        site["read"] += len(rows)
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
    own = [str(x) for x in settings.get("site_searches") or []]      # what to type and which titles to keep, as
    if own:                                                          # `applypilot my setup` writes them
        searches, terms = own, {_fold(x) for x in settings.get("site_titles") or own}
    known = {r[0] for r in conn.execute("SELECT url FROM jobs UNION SELECT application_url FROM jobs") if r[0]}
    def wanted(site: dict) -> bool:
        return sites.usable(site) and not (excludes_agencies(settings) and is_agency(site["name"], settings.get("agencies")))

    others = [s for s in sites.not_on_workday() if wanted(s)]
    # the same searches done a few hours ago are not repeated: a second run continues the first
    signed = [searches, sorted(terms - set(_LATER_TERMS)), client_countries(settings)]
    sign = hashlib.sha1(json.dumps(signed).encode()).hexdigest()[:12]
    stats = {"sites": 0, "found": 0, "new": 0, "bad": 0, "left": 0}
    if not searches:
        return stats
    typed = searches if own else site_searches(searches)

    def finish(site: dict, jobs: list[dict], complete: bool, to_go: int) -> None:
        nonlocal known
        new = store(conn, jobs)
        known = known | {j["url"] for j in jobs}      # a new set: the threads may be reading the old one
        stats["found"] += len(jobs)
        stats["new"] += new
        if jobs or complete:
            log.info("%s: %s, %d titles read (%d to go)", site["name"], f"{new} new matching postings" if new else
                     "nothing new", site.get("read") or 0, to_go)
        if complete:
            sites.mark(site, sign)
        sites.save()

    def ago(todo: list, all_: list) -> str:
        return f" ({len(all_) - len(todo)} done in the last {SEARCH_AGAIN_HOURS} hours)" if len(todo) < len(all_) else ""

    todo = [s for s in others if not sites.done(s, sign)]
    if todo:
        log.info("Career sites not on Workday: %d employers to search%s", len(todo), ago(todo, others))
    for i, site in enumerate(todo, 1):
        try:
            jobs, complete = search_other(sites, site, typed, terms, settings, known)
        except Exception:
            log.exception("%s: career site search failed", site["name"])
            continue
        finish(site, jobs, complete, len(todo) - i)
        stats["left"] += not complete and sites.usable(site)

    every = [s for s in sites.on_workday() if wanted(s)]
    todo = [s for s in every if not sites.done(s, sign)]
    lanes: dict[str, list[dict]] = {}
    for site in todo:
        lanes.setdefault(centre(site), []).append(site)
    log.info("Career sites on Workday: %d employers to search%s", len(todo), ago(todo, every))
    for name in [n for n, ss in lanes.items() if sites.resting(ss[0])]:
        resting = lanes.pop(name)
        stats["left"] += len(resting)
        log.info("Workday %s: refused earlier, %d employers are left for a run in %d hours or later",
                 name, len(resting), REST_HOURS)
    answers: queue.Queue = queue.Queue()

    def lane(name: str, waiting: list[dict]) -> None:
        """One data centre: its employers one after the other, those that refused once more at the end."""
        second, again = False, []
        try:
            while waiting:
                site = waiting.pop(0)
                try:
                    jobs, complete = search_employer(sites, site, typed, terms, settings, known)
                except SlowDown:
                    jobs, complete = [], False
                except Exception:
                    log.exception("%s: career site search failed", site["name"])
                    jobs, complete = [], False
                sites.refused.discard(_key(site))
                if not complete and sites.usable(site):
                    again.append(site)
                answers.put((site, jobs, complete))
                if pace_for(sites, site).blocked:
                    break
                if not waiting and again and not second:
                    waiting, again, second = again, [], True
        finally:
            answers.put((name, len(waiting) + len(again), pace_for(sites, lanes[name][0]).blocked))

    if lanes:
        log.info("Workday data centres are searched side by side, each at its own speed: %s",
                 ", ".join(f"{n} ({len(ss)})" for n, ss in lanes.items()))
    start = time.monotonic()
    to_do = {name: len(ss) for name, ss in lanes.items()}          # the data centres still searched: employers to go
    last_done = dict.fromkeys(lanes, start)
    for name, waiting in lanes.items():
        threading.Thread(target=lane, args=(name, list(waiting)), daemon=True).start()

    def time_left(name: str) -> float:
        """Seconds until a data centre is given up. An employer that refused is no progress: only one that is done counts."""
        until = last_done[name] + PATIENCE_MINUTES * 60
        if pace_for(sites, lanes[name][0]).refusals:
            until = min(until, start + REFUSED_MINUTES * 60)
        return until - time.monotonic()

    while to_do:
        for name in [n for n in to_do if time_left(n) <= 0]:       # let the scoring begin
            pace_for(sites, lanes[name][0]).closed = True
            sites.rest(name)
            sites.save()
            n = to_do.pop(name)
            stats["left"] += n
            log.warning("Workday %s takes too long: %d employers there are left for a run in %d hours or later",
                        name, n, REST_HOURS)
        if not to_do:
            break
        try:                                                       # look again now and then: a refusal shortens the time
            who, jobs, complete = answers.get(timeout=min(30.0, max(0.05, min(map(time_left, to_do)))))
        except queue.Empty:
            continue
        if isinstance(who, str):                       # this data centre is through: (name, employers left, refused?)
            if to_do.pop(who, None) is None:
                continue                               # given up before
            stats["left"] += jobs
            if complete and jobs:
                sites.rest(who)
                sites.save()                           # also when the run is stopped by hand
                log.warning("Workday %s keeps refusing: %d employers there are left for a run in %d hours or later",
                            who, jobs, REST_HOURS)
            continue
        name = centre(who)
        if name in to_do and (complete or not sites.usable(who)):
            to_do[name] -= 1
            last_done[name] = time.monotonic()
        finish(who, jobs, complete, sum(to_do.values()))
    stats["sites"] = len(every) + len(others)
    stats["bad"] = sum(1 for s in every + others if not sites.usable(s))
    sites.save()
    log.info("Career sites done: %d new postings; %d of %d addresses did not work and are left out from now on",
             stats["new"], stats["bad"], stats["sites"])
    if stats["left"]:
        log.warning("%d employers refused or were not reached. Run the same command again in three hours or later: "
                    "it goes on with those and skips the ones already searched.", stats["left"])
    return stats
