"""APEC (cadres / jeunes diplômés) job offers -- EXPERIMENTAL, OFF BY DEFAULT.

Tested 2026-12: apec.fr answers automated calls with an anti-bot (DataDome)
captcha, so this source is disabled unless searches.yaml says `apec: {enabled: true}`.
It never tries to solve or bypass that check: one blocked answer stops the run.
For APEC offers use `applypilot add URL --stdin` (copy the posting text) instead.

apec.fr's robots.txt disallows nothing; its own search page calls a public JSON
web service (POST /cms/webservices/rechercheOffre), and each offer's text comes from
GET /cms/webservices/offre/public?numeroOffre=<id>. Neither is a documented API, so
field names are read defensively and every unexpected answer is logged with the
start of the server's reply -- paste that log if this source stops returning offers.

Politeness: one search call per query, then at most `max_details` detail calls per run,
spaced like a person clicking (REQUEST_GAP).

Optional searches.yaml block (defaults shown):

    apec:
      enabled: true
      results_per_query: 50       # newest first
      max_details: 120            # detail pages fetched per run (new offers only)
"""

from __future__ import annotations

import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from applypilot import config
from applypilot.database import get_connection, store_jobs
from applypilot.discovery.locfilter import location_ok

log = logging.getLogger(__name__)

BASE = "https://www.apec.fr"
SEARCH_URL = BASE + "/cms/webservices/rechercheOffre"
DETAIL_URL = BASE + "/cms/webservices/offre/public"
OFFER_PAGE = BASE + "/candidat/recherche-emploi.html/emploi/detail-offre/{num}"
SITE = "apec"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept": "application/json, text/plain, */*",
           "Content-Type": "application/json", "Origin": BASE,
           "Referer": BASE + "/candidat/recherche-emploi.html/emploi",
           "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8"}
REQUEST_GAP = 0.8

_TAG = re.compile(r"<[^>]+>")


def _clean_html(fragment: str | None) -> str:
    if not fragment:
        return ""
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>", "\n", fragment)
    text = re.sub(r"(?i)<li[^>]*>", "- ", text)
    text = html.unescape(_TAG.sub("", text))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


def _first(d: dict, *keys: str):
    for k in keys:
        v = d.get(k)
        if v not in (None, "", [], {}):
            return v
    return None


def search_body(query: str, size: int) -> dict:
    return {
        "motsCles": query,
        "typeClient": "CADRE",
        "sorts": [{"type": "DATE", "direction": "DESCENDING"}],
        "pagination": {"range": size, "startIndex": 0},
        "activeFiltre": True,
        "lieux": [], "fonctions": [], "statutPoste": [], "typesContrat": [],
        "typesConvention": [], "niveauxExperience": [], "secteursActivite": [],
        "typesTeletravail": [], "idsEtablissement": [], "positionNumbersExcluded": [],
    }


def _parse_date(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):            # epoch milliseconds
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def result_to_job(r: dict) -> dict | None:
    num = _first(r, "numeroOffre", "numOffre", "reference")
    if not num:
        return None
    num = str(num)
    place = str(_first(r, "lieuTexte", "lieu", "localisation") or "").strip()
    company = str(_first(r, "nomCommercial", "nomCompteEtablissement", "entreprise") or "").strip()
    salary = str(_first(r, "salaireTexte", "salaire") or "").strip()
    snippet = _clean_html(_first(r, "texteOffre", "texteHtml", "description"))
    return {
        "num": num,
        "url": OFFER_PAGE.format(num=num),
        "title": str(_first(r, "intitule", "intituleSurbrillance", "titre") or "").strip(),
        "company": company,
        "salary": salary or None,
        "description": snippet[:500] or None,
        "location": f"{place}, France" if place else "France",
        "published": _parse_date(_first(r, "datePublication", "dateValidation", "dateCreation")),
    }


def detail_to_text(d: dict, job: dict) -> str:
    parts = [f"Entreprise : {job['company']}" if job.get("company") else "",
             f"Lieu : {job['location']}",
             f"Salaire : {job['salary']}" if job.get("salary") else ""]
    for key, label in (("texteHtml", ""), ("texteHtmlProfil", "Profil recherché"),
                       ("texteHtmlEntreprise", "Entreprise"), ("texteOffre", ""),
                       ("descriptif", ""), ("profilRecherche", "Profil recherché")):
        text = _clean_html(d.get(key))
        if text and text not in "\n".join(parts):
            parts.append(f"{label} :\n{text}" if label else text)
    contract = _first(d, "libelleTypeContrat", "typeContratLibelle")
    if contract:
        parts.insert(1, f"Contrat : {contract}")
    experience = _first(d, "libelleNiveauExperience", "experienceLibelle")
    if experience:
        parts.insert(2, f"Expérience : {experience}")
    parts.append(f"Source : APEC ({job['url']})")
    return "\n\n".join(p for p in parts if p).strip()


def run_apec_discovery(cfg: dict | None = None, http: httpx.Client | None = None, conn=None) -> dict:
    stats = {"queries": 0, "found": 0, "new": 0, "existing": 0, "filtered": 0,
             "details": 0, "errors": 0}
    cfg = cfg if cfg is not None else (config.load_search_config() or {})
    ap = cfg.get("apec") or {}
    if ap.get("enabled") is not True:
        log.info("APEC: disabled (set apec: {enabled: true} in searches.yaml to try it); skipping.")
        stats["disabled"] = True
        return stats
    size = int(ap.get("results_per_query", 50))
    max_details = int(ap.get("max_details", 120))
    hours = int((cfg.get("defaults") or {}).get("hours_old", 168))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    accept = cfg.get("location_accept") or []
    reject = cfg.get("location_reject_non_remote") or []
    queries = [q["query"] if isinstance(q, dict) else str(q) for q in cfg.get("queries") or []]
    http = http or httpx.Client(timeout=30, headers=HEADERS, follow_redirects=True)
    conn = conn or get_connection()
    now = datetime.now(timezone.utc).isoformat()
    detail_budget = max_details
    consecutive_failures = 0

    for query in queries:
        if consecutive_failures >= 3:
            log.error("APEC: 3 requests in a row failed -- stopping this run (network or site change).")
            break
        stats["queries"] += 1
        try:
            resp = http.post(SEARCH_URL, json=search_body(query, size))
        except httpx.HTTPError as e:
            stats["errors"] += 1
            consecutive_failures += 1
            log.error("APEC [%s] request error: %s", query, e)
            continue
        if "captcha-delivery.com" in resp.text[:2000] or "datadome" in resp.headers.get("server", "").lower():
            stats["errors"] += 1
            stats["blocked"] = True
            log.error("APEC: the site answered with an anti-bot captcha (DataDome). Automated search is not "
                      "possible and will not be forced; set apec: {enabled: false} in searches.yaml and add "
                      "APEC offers with `applypilot add URL --stdin`.")
            break
        if resp.status_code != 200:
            stats["errors"] += 1
            consecutive_failures += 1
            log.error("APEC [%s] HTTP %d: %s", query, resp.status_code, resp.text[:300])
            if resp.status_code in (403, 429):
                log.error("APEC: blocked or rate limited -- stopping this run.")
                break
            continue
        try:
            data = resp.json()
        except ValueError:
            stats["errors"] += 1
            log.error("APEC [%s] reply is not JSON: %s", query, resp.text[:300])
            continue
        consecutive_failures = 0
        results = (data.get("resultats") or data.get("results") or data.get("offres") or []) \
            if isinstance(data, dict) else []
        if not results and isinstance(data, dict):
            log.info("APEC [%s] 0 results (reply keys: %s)", query, ", ".join(list(data)[:12]))
        stats["found"] += len(results)

        kept: list[dict] = []
        for r in results:
            job = result_to_job(r) if isinstance(r, dict) else None
            if job is None:
                stats["filtered"] += 1
                continue
            if job["published"] and job["published"] < cutoff:
                stats["filtered"] += 1
                continue
            if not location_ok(job["location"], accept, reject, text=job["title"]):
                stats["filtered"] += 1
                continue
            kept.append(job)
        new, existing = store_jobs(conn, kept, site=SITE, strategy="api")
        stats["new"] += new
        stats["existing"] += existing

        # Full text for rows not enriched yet (new ones), within the per-run budget
        for job in kept:
            row = conn.execute("SELECT full_description FROM jobs WHERE url = ?", (job["url"],)).fetchone()
            if not row or row[0] or detail_budget <= 0:
                continue
            time.sleep(REQUEST_GAP)
            detail_budget -= 1
            try:
                d = http.get(DETAIL_URL, params={"numeroOffre": job["num"]},
                             headers={k: v for k, v in HEADERS.items() if k != "Content-Type"})
                if d.status_code != 200:
                    log.warning("APEC detail %s HTTP %d: %s", job["num"], d.status_code, d.text[:200])
                    continue
                text = detail_to_text(d.json(), job)
            except (httpx.HTTPError, ValueError) as e:
                log.warning("APEC detail %s failed: %s", job["num"], e)
                continue
            if len(text) < 300:
                continue                     # too thin: leave it to the enrich stage
            conn.execute(
                "UPDATE jobs SET full_description = ?, application_url = ?, detail_scraped_at = ? WHERE url = ?",
                (text, job["url"], now, job["url"]),
            )
            stats["details"] += 1
        conn.commit()
        log.info("APEC [\"%s\"] %d results, %d kept -> %d new, %d dupes", query, len(results),
                 len(kept), new, existing)
        time.sleep(REQUEST_GAP)

    log.info("APEC done: %d found, %d new, %d with full text, %d filtered, %d errors",
             stats["found"], stats["new"], stats["details"], stats["filtered"], stats["errors"])
    return stats
