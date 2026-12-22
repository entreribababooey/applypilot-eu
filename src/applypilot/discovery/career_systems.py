"""Career sites that do not run on Workday: Phenom, SuccessFactors, Eightfold and Oracle.

Each system answers in its own way, but the same way at every employer that uses it:
- Phenom: POST {site}/widgets, the JSON call of the site's own search page; filter by country name.
- SuccessFactors: the search page itself (HTML), filtered by country code.
- Eightfold: GET {site}/api/pcsx/search (older sites: /api/apply/v2/jobs), one place at a time.
- Oracle Recruiting Cloud: GET {site}/hcmRestApi/.../recruitingCEJobRequisitions; filter by the id of a country.

A posting is {"title", "url", "places": [...], "ref", "links": [other addresses of the same page]}.
robots.txt is read first; a site that closes its search to programs is left alone.
"""

import json
import logging
import re
import urllib.error
import urllib.request
from html import unescape
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse

from bs4 import BeautifulSoup

from applypilot.client import detect_country
from applypilot.discovery import workday
from applypilot.discovery.pace import Pace

log = logging.getLogger(__name__)

PHENOM, SUCCESSFACTORS, EIGHTFOLD, ORACLE = "phenom", "successfactors", "eightfold", "oracle"
LABELS = {PHENOM: "Phenom", SUCCESSFACTORS: "SuccessFactors", EIGHTFOLD: "Eightfold", ORACLE: "Oracle"}
MAX_PAGES = 5
PHENOM_SIZE = 100
ORACLE_SIZE = 200
_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
_ISO = {"Switzerland": "CH", "Ireland": "IE", "Iceland": "IS", "Luxembourg": "LU", "Monaco": "MC", "Belgium": "BE",
        "United Kingdom": "GB", "France": "FR", "Canada": "CA"}
_paces: dict[str, Pace] = {}
_robots: dict[str, list[tuple[bool, str]]] = {}


class NotAllowed(Exception):
    """robots.txt closes the search of this site to programs."""


class Unreadable(Exception):
    """The site answered something else than this system does."""


# ── addresses ────────────────────────────────────────────────────────────────

def _site(kind: str, base_url: str, site_id: str, domain: str | None = None) -> dict:
    return {"kind": kind, "base_url": base_url, "site_id": site_id, **({"domain": domain} if domain else {})}


def parse_site(url: str | None, kind: str | None = None) -> dict | None:
    """The career site behind the address of one of its postings, or, with `kind`, its own address."""
    p = urlparse(str(url or ""))
    host = (p.hostname or "").lower()
    if not p.scheme.startswith("http") or not host or re.search(r"\bsuccessfactors\.(com|eu)$|\bsapsf\.", host):
        return None
    base = f"https://{host}"
    oracle = re.match(r"^/hcmUI/CandidateExperience/[\w-]+/sites/([\w-]+)", p.path, re.I)
    if oracle:
        return _site(ORACLE, base, oracle.group(1))
    locale = re.match(r"^/([a-z]{2,10}(?:-[a-z]{2,10})?)/([a-z]{2}(?:-[a-z]{2})?)(?=/job/|/?$)", p.path, re.I)
    if locale and (kind == PHENOM or (kind is None and "/job/" in p.path)):
        return _site(PHENOM, base, f"{locale.group(1)}/{locale.group(2)}".lower())
    domain = (parse_qs(p.query).get("domain") or [None])[0]
    if kind == EIGHTFOLD or (kind is None and (
            re.match(r"^/careers/job/\d{9,}", p.path) or
            (p.path.rstrip("/") == "/careers" and (parse_qs(p.query).get("pid") or [""])[0].isdigit()))):
        return _site(EIGHTFOLD, base, "careers", domain)
    if kind == SUCCESSFACTORS or (kind is None and re.match(r"^(?:/[\w-]+)?/job/[^/]+/\d{6,}/?$", p.path)):
        return _site(SUCCESSFACTORS, base, "search")
    return None


# ── requests ─────────────────────────────────────────────────────────────────

def _read(url: str, body: dict | None = None) -> str:
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None)
    req.add_header("User-Agent", _AGENT)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    with workday._urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", "replace")


def robots_rules(text: str) -> tuple[list[tuple[bool, str]], float]:
    """(allowed?, path) rules for every program ("User-agent: *"), and the wait asked between two requests."""
    rules, delay, agents, in_rules = [], 0.0, [], False
    for line in text.splitlines():
        key, _, value = line.split("#")[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            agents = [value] if in_rules else [*agents, value]
            in_rules = False
        elif key in ("allow", "disallow", "crawl-delay"):
            in_rules = True
            if "*" not in agents:
                continue
            if key == "crawl-delay":
                delay = float(value) if re.fullmatch(r"\d+(\.\d+)?", value) else delay
            elif value:
                rules.append((key == "allow", value))
    return rules, delay


def robots_allow(rules: list[tuple[bool, str]], path: str) -> bool:
    """The longest rule that fits counts (RFC 9309), so "Disallow: /" with "Allow: /careers" opens /careers.
    Python's own reader took the first one that fits until recently."""
    best = (-1, True)
    for allow, rule in rules:
        end = rule.endswith("$")
        pattern = ".*".join(re.escape(x) for x in rule.rstrip("$").split("*")) + ("$" if end else "")
        if re.match(pattern, path):
            best = max(best, (len(rule), allow))
    return best[1]


def _check_robots(site: dict, path: str) -> None:
    base = site["base_url"]
    if base not in _robots:
        try:
            rules, delay = robots_rules(_read(base + "/robots.txt"))
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                raise
            rules, delay = [], 0.0                  # no robots.txt: nothing is closed
        _robots[base] = rules
        pace = _paces[base]
        pace.base = min(max(pace.base, delay), 30.0)
        pace.gap = max(pace.gap, pace.base)
    if not robots_allow(_robots[base], path):
        raise NotAllowed(f"robots.txt closes {path.split('?')[0]}")


def _ask(site: dict, path: str, body: dict | None = None) -> str:
    pace = _paces.setdefault(site["base_url"], Pace(base=2.0, slowest=10.0, waits=(30,)))
    pace.call(_check_robots, site, path) if site["base_url"] not in _robots else _check_robots(site, path)
    return pace.call(_read, site["base_url"] + path, body)


def _json(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError as e:
        raise Unreadable("no JSON in the answer") from e
    if not isinstance(data, dict):
        raise Unreadable("unexpected JSON in the answer")
    return data


def country_of(place: str) -> str | None:
    """Country at the end of a full place name ("Paris, Texas, United States" is not France)."""
    return detect_country(str(place).split(",")[-1].strip())


# ── Phenom ───────────────────────────────────────────────────────────────────

def _phenom(site: dict, body: dict) -> dict:
    country, lang = site["site_id"].split("/")
    return _json(_ask(site, "/widgets", {"lang": f"{lang}_{country}", "country": country, "deviceType": "desktop",
                                         "siteType": "external", **body}))


def _phenom_list(site: dict, text: str, countries: list[str], keep, pages: int) -> list[dict]:
    def ask(start: int, picked: dict) -> tuple[list[dict], int, dict]:
        got = _phenom(site, {"pageName": "search-results", "ddoKey": "refineSearch", "keywords": text, "from": start,
                             "size": PHENOM_SIZE, "jobs": True, "counts": True, "global": True,
                             "all_fields": ["country"], "selected_fields": picked}).get("refineSearch")
        if not isinstance(got, dict):
            raise Unreadable("no search results in the answer")
        data = got.get("data") or {}
        return data.get("jobs") or [], int(got.get("totalHits") or 0), data

    picked: dict = {}
    jobs, total, data = ask(0, picked)
    site["hits"] = total
    if countries and total > len(jobs):
        values = next((a.get("value") for a in data.get("aggregations") or []
                       if isinstance(a, dict) and a.get("field") == "country"), None)
        if isinstance(values, dict) and values:
            names = [n for n in values if detect_country(n) in countries]
            if not names:
                return []
            picked = {"country": names}
            jobs, total, data = ask(0, picked)
    out, seen = [], 0
    for page in range(pages):
        if page:
            jobs, _, _ = ask(seen, picked)
        seen += len(jobs)
        for j in jobs:
            places = [str(x) for x in j.get("multi_location") or [] if x and isinstance(x, str)] or \
                [", ".join(str(x) for x in (j.get("city") or j.get("location"), j.get("country")) if x)]
            ids = list(dict.fromkeys(str(x) for x in (j.get("jobId"), j.get("jobSeqNo")) if x))
            if not ids:
                continue
            links = [f"{site['base_url']}/{site['site_id']}/job/{x}" for x in ids]
            out.append({"title": j.get("title") or "", "url": links[0], "links": links, "places": places,
                        "ref": ids[0], "apply": j.get("applyUrl") or ""})
        if not jobs or seen >= total or not any(keep(j.get("title") or "") for j in jobs):
            break
    return out


def _phenom_text(site: dict, job: dict) -> str:
    got = _phenom(site, {"pageName": "job", "ddoKey": "jobDetail", "jobId": job["ref"]}).get("jobDetail") or {}
    return str((((got.get("data") or {}).get("job")) or {}).get("description") or "")


# ── SuccessFactors ───────────────────────────────────────────────────────────

_SF_CODE = re.compile(r"(?:^|,\s*)([A-Z]{2})(?:,\s*[\w -]*\d[\w -]*)?\s*$")       # "Vevey, VD, CH, 1800" -> CH


def _sf_place(text: str) -> str:
    """The place with its country's name instead of the code; unknown codes stay as they are."""
    text = " ".join(text.split())
    m = _SF_CODE.search(text)
    if not m:
        return text
    name = next((c for c, code in _ISO.items() if code == m.group(1)), m.group(1))
    return f"{text[:m.start()].strip(' ,')}, {name}".strip(", ")


def _sf_rows(site: dict, html: str) -> tuple[list[dict], int]:
    soup = BeautifulSoup(html, "html.parser")
    rows: dict[str, dict] = {}
    for a in soup.select('a[href*="/job/"]'):
        m = re.search(r"/job/[^/]+/(\d{6,})/?", a.get("href") or "")
        title = a.get_text(" ", strip=True)
        if not m or not title or m.group(1) in rows:                # each posting is printed twice
            continue
        box = a.find_parent("tr") or a.find_parent("li") or a.parent
        where = box.select_one(".jobLocation") if box else None
        rows[m.group(1)] = {"title": title, "url": urljoin(site["base_url"], a["href"].split("?")[0]), "ref": m.group(1),
                            "places": [_sf_place(where.get_text(" ", strip=True))] if where else []}
    label = soup.select_one(".paginationLabel")
    nums = re.findall(r"\d[\d.,\u202f\u00a0]*", label.get_text(" ", strip=True)) if label else \
        re.findall(r"\bof\s*<b>\s*([\d.,]+)\s*</b>", html)[:1]
    return list(rows.values()), int(re.sub(r"\D", "", nums[-1])) if nums else len(rows)


def _sf_list(site: dict, text: str, countries: list[str], keep, pages: int) -> list[dict]:
    def read(country: str | None, most: int) -> list[dict]:
        out, start = [], 0
        for _ in range(most):
            query = {"q": text, **({"optionsFacetsDD_country": _ISO[country]} if country else {}),
                     **({"startrow": start} if start else {})}
            html = _ask(site, "/search/?" + urlencode(query))
            rows, total = _sf_rows(site, html)
            if not rows and not start and "jobTitle" not in html and "/search" not in html:
                raise Unreadable("no SuccessFactors search page")
            out += rows
            start += len(rows)
            if not rows or start >= total or not any(keep(r["title"]) for r in rows):
                break
        return out

    if not countries:
        return read(None, pages)
    found: list[dict] = []
    for country in countries:
        rows = read(country, pages)
        elsewhere = [r for r in rows if r["places"] and country_of(r["places"][0]) != country]
        if len(elsewhere) > len(rows) / 2:                            # this site does not know the filter
            return read(None, pages * 2)
        found += [dict(r, places=r["places"] or [country]) for r in rows]
    return found


def _sf_text(site: dict, job: dict) -> str:
    soup = BeautifulSoup(_ask(site, urlparse(job["url"]).path), "html.parser")
    box = soup.select_one('[itemprop="description"]') or soup.select_one(".jobdescription")
    return str(box) if box else ""


# ── Eightfold ────────────────────────────────────────────────────────────────

def _ef_domain(site: dict) -> str:
    """The employer's own domain, which every request must name; the career page holds it."""
    if not site.get("domain"):
        m = re.search(r"""["']domain["']\s*:\s*["']([\w-]+(?:\.[\w-]+)+)["']""", unescape(_ask(site, "/careers")))
        site["domain"] = m.group(1) if m else ".".join(urlparse(site["base_url"]).hostname.split(".")[-2:])
    return site["domain"]


def _ef_get(site: dict, new: str, old: str, query: dict) -> dict:
    if not site.get("older"):
        try:
            return _json(_ask(site, f"/api/pcsx/{new}?" + urlencode(query))).get("data") or {}
        except urllib.error.HTTPError as e:
            if e.code != 403 or "pcsx" not in (e.read() or b"").decode("utf-8", "replace").lower():
                raise
            site["older"] = True                                       # not switched to the new interface yet
    return _json(_ask(site, f"/api/apply/v2/jobs{old}?" + urlencode({k: v for k, v in query.items() if k != "position_id"})))


def _ef_list(site: dict, text: str, countries: list[str], keep, pages: int) -> list[dict]:
    out: dict[str, dict] = {}
    for country in countries or [None]:
        start = 0
        for _ in range(pages):
            got = _ef_get(site, "search", "", {"domain": _ef_domain(site), "query": text, "start": start,
                                               **({"location": country} if country else {})})
            rows = got.get("positions")
            if rows is None:
                raise Unreadable("no search results in the answer")
            for r in rows:
                places = [str(x) for x in r.get("locations") or [r.get("location")] if x]
                url = urljoin(site["base_url"], r.get("positionUrl") or f"/careers/job/{r.get('id')}")
                out.setdefault(str(r.get("id")), {"title": r.get("name") or "", "url": url, "places": places,
                                                  "ref": str(r.get("id"))})
            start += len(rows)
            if not rows or start >= int(got.get("count") or 0) or not any(keep(r.get("name") or "") for r in rows):
                break
    if countries and not out:                                          # nothing there, or nothing anywhere?
        site["hits"] = int(_ef_get(site, "search", "", {"domain": _ef_domain(site), "query": text, "start": 0}).get("count") or 0)
    return list(out.values())


def _ef_text(site: dict, job: dict) -> str:
    got = _ef_get(site, "position_details", f"/{job['ref']}", {"position_id": job["ref"], "domain": _ef_domain(site)})
    return str(got.get("jobDescription") or got.get("job_description") or "")


# ── Oracle Recruiting Cloud ──────────────────────────────────────────────────

def _oracle(site: dict, resource: str, expand: str, finder: str) -> dict:
    # Without `expand` the answer holds the number of postings but not the postings
    got = _json(_ask(site, f"/hcmRestApi/resources/latest/{resource}?onlyData=true&expand={expand}&finder="
                     + quote(finder, safe=";,=")))
    if not isinstance(got.get("items"), list):
        raise Unreadable("no search results in the answer")
    return (got["items"] or [{}])[0]


def _oracle_list(site: dict, text: str, countries: list[str], keep, pages: int) -> list[dict]:
    words = " ".join(re.sub(r"[^\w&+/ -]", " ", text).split())           # , ; = " have a meaning in the finder

    def ask(start: int, picked: list[str]) -> tuple[list[dict], int, dict]:
        where = f",selectedLocationsFacet={';'.join(picked)}" if picked else ""
        got = _oracle(site, "recruitingCEJobRequisitions", "requisitionList.secondaryLocations",
                      f'findReqs;siteNumber={site["site_id"]},facetsList=LOCATIONS,limit={ORACLE_SIZE},offset={start},'
                      f'keyword="{words}"{where},sortBy=RELEVANCY')
        return got.get("requisitionList") or [], int(got.get("TotalJobsCount") or 0), got

    def place(name: str | None, code: str | None) -> str:
        country = next((c for c, iso in _ISO.items() if iso == code), code or "")
        name = str(name or "").strip()
        return name if not country or country_of(name) == country else ", ".join(x for x in (name, country) if x)

    picked: list[str] = []
    jobs, total, first = ask(0, picked)
    if countries and total > len(jobs):
        picked = [str(f["Id"]) for f in first.get("locationsFacet") or []
                  if isinstance(f, dict) and f.get("Id") and str(f.get("Name") or "").strip() in countries]
        if picked:
            jobs, total, _ = ask(0, picked)
    out, seen = [], 0
    for page in range(pages):
        if page:
            jobs, _, _ = ask(seen, picked)
        seen += len(jobs)
        for j in jobs:
            if not j.get("Id"):
                continue
            places = [place(j.get("PrimaryLocation"), j.get("PrimaryLocationCountry"))] + \
                [place(x.get("Name"), x.get("CountryCode")) for x in j.get("secondaryLocations") or [] if isinstance(x, dict)]
            out.append({"title": j.get("Title") or "", "ref": str(j["Id"]), "places": [x for x in dict.fromkeys(places) if x],
                        "url": f"{site['base_url']}/hcmUI/CandidateExperience/en/sites/{site['site_id']}/job/{j['Id']}"})
        if not jobs or seen >= total or not any(keep(j.get("Title") or "") for j in jobs):
            break
    return out


def _oracle_text(site: dict, job: dict) -> str:
    got = _oracle(site, "recruitingCEJobRequisitionDetails", "all", f'ById;Id="{job["ref"]}",siteNumber={site["site_id"]}')
    return "\n".join(str(got[k]) for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")
                     if got.get(k))


# ── the same two questions for every system ──────────────────────────────────

_LIST = {PHENOM: _phenom_list, SUCCESSFACTORS: _sf_list, EIGHTFOLD: _ef_list, ORACLE: _oracle_list}
_TEXT = {PHENOM: _phenom_text, SUCCESSFACTORS: _sf_text, EIGHTFOLD: _ef_text, ORACLE: _oracle_text}


def listing(site: dict, text: str, countries: list[str], keep=lambda title: True, pages: int = MAX_PAGES) -> list[dict]:
    """Postings for these words in these countries (none: everywhere), as long as titles pass `keep`."""
    countries = [c for c in countries or [] if c in _ISO]
    return _LIST[site["kind"]](site, text, countries, keep, pages)


def full_text(site: dict, job: dict) -> str:
    return workday.strip_html(_TEXT[site["kind"]](site, job)).strip()
