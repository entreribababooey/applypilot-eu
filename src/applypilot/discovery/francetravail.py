"""France Travail (ex-Pôle emploi) job offers via the official "Offres d'emploi v2" API.

Access: create a free application on https://francetravail.io, subscribe it to the
"API Offres d'emploi" and put the credentials in api_keys.env:

    FRANCE_TRAVAIL_CLIENT_ID=...
    FRANCE_TRAVAIL_CLIENT_SECRET=...

Without them this source is skipped. Every query from searches.yaml runs once per
group of up to 5 départements (the API's limit for the `departement` filter). Each
offer comes back with its full description, so stored rows are marked as enriched and
the enrich stage does not scrape them again.

Licence: the data is for the user's own job search. Offers stay in the local database
and the dashboard links back to the original France Travail page.

Optional searches.yaml block (defaults shown):

    francetravail:
      departements: ["75", "92", "93", "94", "69"]
      type_contrat: ["CDI", "CDD", "MIS"]     # MIS = intérim
      publiee_depuis: 7                        # 1, 3, 7, 14 or 31 days (default: from defaults.hours_old)
      max_per_query: 150                       # up to 1150 (the API ceiling)
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone

import httpx

from applypilot import config
from applypilot.database import get_connection, store_jobs
from applypilot.discovery.locfilter import location_ok

log = logging.getLogger(__name__)

TOKEN_URL = "https://entreprise.francetravail.fr/connexion/oauth2/access_token"
SEARCH_URL = "https://api.francetravail.io/partenaire/offresdemploi/v2/offres/search"
SCOPE = "api_offresdemploiv2 o2dsoffre"
SITE = "francetravail"
OFFER_PAGE = "https://candidat.francetravail.fr/offres/recherche/detail/{id}"

PAGE_SIZE = 150          # API maximum per call
API_CEILING = 1150       # first index <= 1000, last <= 1149
REQUEST_GAP = 0.15       # published limit: 10 calls / second
MAX_DEPTS_PER_CALL = 5
PUBLISHED_WINDOWS = (1, 3, 7, 14, 31)
DEFAULT_DEPTS = ["75", "92", "93", "94", "69"]
DEFAULT_CONTRACTS = ["CDI", "CDD", "MIS"]


class FranceTravailError(RuntimeError):
    pass


def credentials() -> tuple[str, str] | None:
    cid = os.environ.get("FRANCE_TRAVAIL_CLIENT_ID", "").strip()
    secret = os.environ.get("FRANCE_TRAVAIL_CLIENT_SECRET", "").strip()
    return (cid, secret) if cid and secret else None


def is_configured() -> bool:
    return credentials() is not None


class _Client:
    def __init__(self, client_id: str, client_secret: str, http: httpx.Client | None = None):
        self.client_id = client_id
        self.client_secret = client_secret
        self.http = http or httpx.Client(timeout=30)
        self._token: str | None = None
        self._expires_at = 0.0
        self._last_call = 0.0

    def token(self) -> str:
        if self._token and time.time() < self._expires_at - 60:
            return self._token
        resp = self.http.post(
            TOKEN_URL,
            params={"realm": "/partenaire"},
            data={"grant_type": "client_credentials", "client_id": self.client_id,
                  "client_secret": self.client_secret, "scope": SCOPE},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if resp.status_code != 200:
            raise FranceTravailError(
                f"token request failed (HTTP {resp.status_code}): {resp.text[:300]} -- "
                "check FRANCE_TRAVAIL_CLIENT_ID / SECRET and that the application is subscribed "
                "to 'API Offres d'emploi' on francetravail.io"
            )
        data = resp.json()
        self._token = data["access_token"]
        self._expires_at = time.time() + int(data.get("expires_in", 1200))
        return self._token

    def search(self, params: dict) -> tuple[list[dict], int | None]:
        """One page. Returns (offers, total) -- total parsed from Content-Range when present."""
        for attempt in range(4):
            gap = REQUEST_GAP - (time.time() - self._last_call)
            if gap > 0:
                time.sleep(gap)
            self._last_call = time.time()
            resp = self.http.get(SEARCH_URL, params=params,
                                 headers={"Authorization": f"Bearer {self.token()}",
                                          "Accept": "application/json"})
            if resp.status_code == 204:
                return [], 0
            if resp.status_code in (200, 206):
                total = None
                cr = resp.headers.get("Content-Range", "")
                if "/" in cr:
                    try:
                        total = int(cr.rsplit("/", 1)[1])
                    except ValueError:
                        total = None
                return resp.json().get("resultats") or [], total
            if resp.status_code == 401 and attempt == 0:
                self._token = None          # expired token: fetch a new one once
                continue
            if resp.status_code in (429, 500, 502, 503):
                time.sleep(1.5 * (attempt + 1))
                continue
            raise FranceTravailError(f"search failed (HTTP {resp.status_code}): {resp.text[:300]}")
        raise FranceTravailError("search failed after retries (rate limited or server error)")


def _window_days(cfg: dict) -> int:
    ft = cfg.get("francetravail") or {}
    if ft.get("publiee_depuis"):
        wanted = int(ft["publiee_depuis"])
    else:
        hours = int((cfg.get("defaults") or {}).get("hours_old", 168))
        wanted = max(1, round(hours / 24))
    return min(PUBLISHED_WINDOWS, key=lambda d: (d < wanted, abs(d - wanted)))


def _chunks(items: list[str], size: int) -> list[list[str]]:
    return [items[i:i + size] for i in range(0, len(items), size)] or [[]]


def offer_to_job(offer: dict) -> dict | None:
    """Map one API offer to a jobs row (plus enrichment fields). None = skip."""
    if offer.get("alternance"):
        return None                              # apprenticeship / work-study: never wanted
    oid = offer.get("id")
    origin = offer.get("origineOffre") or {}
    url = origin.get("urlOrigine") or (OFFER_PAGE.format(id=oid) if oid else None)
    if not url:
        return None
    lieu = offer.get("lieuTravail") or {}
    place = (lieu.get("libelle") or "").strip()
    location = f"{place}, France" if place else "France"
    company = ((offer.get("entreprise") or {}).get("nom") or "").strip()
    contract = offer.get("typeContratLibelle") or offer.get("typeContrat") or ""
    salary = ((offer.get("salaire") or {}).get("libelle") or "").strip()
    experience = offer.get("experienceLibelle") or ""
    desc = (offer.get("description") or "").strip()
    contact = offer.get("contact") or {}
    partners = origin.get("partenaires") or []
    apply_url = contact.get("urlPostulation") or (partners[0].get("url") if partners else None) or url

    facts = [f"Entreprise : {company}" if company else "",
             f"Lieu : {place}" if place else "",
             f"Contrat : {contract}" if contract else "",
             f"Expérience : {experience}" if experience else "",
             f"Salaire : {salary}" if salary else "",
             f"Durée de travail : {offer['dureeTravailLibelle']}" if offer.get("dureeTravailLibelle") else ""]
    skills = [c.get("libelle", "") for c in offer.get("competences") or [] if c.get("libelle")]
    langs = [l.get("libelle", "") for l in offer.get("langues") or [] if l.get("libelle")]
    full = "\n".join(f for f in facts if f)
    full += f"\n\n{desc}" if desc else ""
    if skills:
        full += "\n\nCompétences : " + "; ".join(skills)
    if langs:
        full += "\nLangues : " + "; ".join(langs)
    full += "\n\nSource : France Travail (" + url + ")"

    return {
        "url": url,
        "title": (offer.get("intitule") or "").strip(),
        "company": company or None,
        "salary": salary or None,
        "description": desc[:500] if desc else None,
        "location": location,
        "country": "France",
        "full_description": full.strip(),
        "application_url": apply_url,
    }


def run_francetravail_discovery(cfg: dict | None = None, client: _Client | None = None,
                                conn=None) -> dict:
    """Search every configured query; store new offers already enriched."""
    stats = {"queries": 0, "found": 0, "new": 0, "existing": 0, "filtered": 0, "errors": 0}
    if client is None:
        creds = credentials()
        if not creds:
            log.info("France Travail: no FRANCE_TRAVAIL_CLIENT_ID / SECRET in api_keys.env; skipping.")
            return stats
        client = _Client(*creds)
    cfg = cfg if cfg is not None else (config.load_search_config() or {})
    ft = cfg.get("francetravail") or {}
    from applypilot.client import francetravail_departements, search_queries
    client_depts = francetravail_departements(cfg)
    if client_depts is False:
        log.info("France Travail: the client has no location in France; skipping.")
        return stats
    if client_depts is not None:
        depts = client_depts                     # [] = whole of France
    else:
        depts = [str(d) for d in (ft.get("departements") or DEFAULT_DEPTS)]
    contracts = [str(c) for c in (ft.get("type_contrat") or DEFAULT_CONTRACTS)]
    max_per_query = min(int(ft.get("max_per_query", PAGE_SIZE)), API_CEILING)
    days = _window_days(cfg)
    accept = cfg.get("location_accept") or []
    reject = cfg.get("location_reject_non_remote") or []
    queries = [q["query"] if isinstance(q, dict) else str(q) for q in search_queries(cfg)]
    conn = conn or get_connection()
    now = datetime.now(timezone.utc).isoformat()

    log.info("France Travail: %d queries x %d département group(s), last %d days, contracts %s",
             len(queries), len(_chunks(depts, MAX_DEPTS_PER_CALL)), days, ",".join(contracts))
    for query in queries:
        for group in _chunks(depts, MAX_DEPTS_PER_CALL):
            stats["queries"] += 1
            params = {"motsCles": query, "publieeDepuis": days, "sort": 1}
            if group:
                params["departement"] = ",".join(group)
            if contracts:
                params["typeContrat"] = ",".join(contracts)
            jobs: list[dict] = []
            start = 0
            try:
                while start < max_per_query:
                    end = min(start + PAGE_SIZE, max_per_query) - 1
                    offers, total = client.search({**params, "range": f"{start}-{end}"})
                    for offer in offers:
                        job = offer_to_job(offer)
                        if job is None:
                            stats["filtered"] += 1
                        elif not location_ok(job["location"], accept, reject, text=job["title"]):
                            stats["filtered"] += 1
                        else:
                            jobs.append(job)
                    stats["found"] += len(offers)
                    if not offers or len(offers) < end - start + 1 or (total is not None and end + 1 >= total):
                        break
                    start = end + 1
            except FranceTravailError as e:
                stats["errors"] += 1
                log.error("France Travail [%s] %s: %s", query, ",".join(group), e)
                if "token request failed" in str(e):
                    return stats            # bad credentials: no point trying other queries
                continue
            new, existing = store_jobs(conn, jobs, site=SITE, strategy="api")
            for job in jobs:
                conn.execute(
                    "UPDATE jobs SET full_description = ?, application_url = ?, detail_scraped_at = ? "
                    "WHERE url = ? AND full_description IS NULL",
                    (job["full_description"], job["application_url"], now, job["url"]),
                )
            conn.commit()
            stats["new"] += new
            stats["existing"] += existing
            log.info("France Travail [\"%s\" in %s] %d kept -> %d new, %d dupes",
                     query, ",".join(group) or "France", len(jobs), new, existing)
    log.info("France Travail done: %d found, %d new, %d dupes, %d filtered, %d errors",
             stats["found"], stats["new"], stats["existing"], stats["filtered"], stats["errors"])
    return stats
