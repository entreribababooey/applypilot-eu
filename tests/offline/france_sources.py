"""Offline tests for the France Travail and APEC discovery sources (httpx MockTransport)."""
import json
import os
import tempfile
from pathlib import Path

tmp = tempfile.mkdtemp()
os.environ["APPLYPILOT_DIR"] = tmp
import _common  # noqa: E402,F401  (import path)

import httpx  # noqa: E402

from applypilot.database import init_db  # noqa: E402
from applypilot.discovery import apec, francetravail as ft  # noqa: E402

CFG = {
    "defaults": {"hours_old": 168},
    "queries": [{"query": "Marketing Automation", "tier": 1}],
    "location_accept": ["France", "Paris", "Lyon"],
    "location_reject_non_remote": ["United States"],
    "apec": {"enabled": True},
    "francetravail": {"departements": ["75", "92", "93", "94", "69", "13"], "type_contrat": ["CDI", "CDD"]},
}

# ---------------- France Travail ----------------
calls = {"token": 0, "search": []}


def offer(i, **kw):
    o = {"id": f"20{i}", "intitule": f"Chargé marketing automation {i}",
         "description": "Pilotage des campagnes Marketo, reporting KPI. " * 10,
         "lieuTravail": {"libelle": "75 - Paris 9e Arrondissement"},
         "entreprise": {"nom": f"Société {i}"}, "typeContrat": "CDI", "typeContratLibelle": "Contrat à durée indéterminée",
         "experienceLibelle": "Débutant accepté", "salaire": {"libelle": "Annuel de 38000 Euros"},
         "competences": [{"libelle": "Marketo"}], "langues": [{"libelle": "Anglais"}],
         "origineOffre": {"urlOrigine": f"https://candidat.francetravail.fr/offres/recherche/detail/20{i}",
                          "partenaires": [{"url": f"https://jobs.example.com/{i}"}]}}
    o.update(kw)
    return o


def ft_handler(request: httpx.Request):
    if "access_token" in str(request.url):
        calls["token"] += 1
        body = dict(x.split("=") for x in request.content.decode().split("&"))
        assert body["grant_type"] == "client_credentials" and body["client_id"] == "cid"
        assert request.url.params["realm"] == "/partenaire"
        return httpx.Response(200, json={"access_token": "TOK", "expires_in": 1499})
    assert request.headers["Authorization"] == "Bearer TOK"
    p = dict(request.url.params)
    calls["search"].append(p)
    if p["departement"] == "13":
        return httpx.Response(204)
    offers = [offer(1), offer(2, alternance=True),
              offer(3, lieuTravail={"libelle": "New York, United States"}), offer(1)]
    return httpx.Response(206, json={"resultats": offers}, headers={"Content-Range": "offres 0-3/4"})


conn = init_db(Path(tmp) / "t.db")
client = ft._Client("cid", "sec", http=httpx.Client(transport=httpx.MockTransport(ft_handler)))
stats = ft.run_francetravail_discovery(cfg=CFG, client=client, conn=conn)
print("FT stats", stats)
assert calls["token"] == 1, "token must be cached"
depts = [c["departement"] for c in calls["search"]]
assert depts == ["75,92,93,94,69", "13"], depts            # chunks of 5
first = calls["search"][0]
assert first["motsCles"] == "Marketing Automation" and first["typeContrat"] == "CDI,CDD"
assert first["publieeDepuis"] == "7" and first["range"] == "0-149", first
assert stats["new"] == 1 and stats["filtered"] == 2 and stats["existing"] == 1, stats
row = dict(conn.execute("SELECT * FROM jobs WHERE site='francetravail'").fetchone())
assert row["location"] == "75 - Paris 9e Arrondissement, France"
assert row["application_url"] == "https://jobs.example.com/1"
assert row["detail_scraped_at"] and "Entreprise : Société 1" in row["full_description"]
assert "Compétences : Marketo" in row["full_description"] and "Source : France Travail" in row["full_description"]

# window mapping
assert ft._window_days({"defaults": {"hours_old": 72}}) == 3
assert ft._window_days({"defaults": {"hours_old": 24}}) == 1
assert ft._window_days({"defaults": {"hours_old": 240}}) == 14
assert ft._window_days({"francetravail": {"publiee_depuis": 31}}) == 31

# bad credentials stop the run after one error
bad = ft._Client("x", "y", http=httpx.Client(transport=httpx.MockTransport(
    lambda r: httpx.Response(400, json={"error": "invalid_client"}))))
s2 = ft.run_francetravail_discovery(cfg=CFG, client=bad, conn=conn)
assert s2["errors"] == 1 and s2["queries"] == 1, s2

# no credentials -> skipped
os.environ.pop("FRANCE_TRAVAIL_CLIENT_ID", None)
assert ft.run_francetravail_discovery(cfg=CFG, conn=conn)["queries"] == 0
print("France Travail OK")

# ---------------- APEC ----------------
from datetime import datetime, timedelta, timezone  # noqa: E402

recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
apec_calls = {"search": [], "detail": []}


def apec_handler(request: httpx.Request):
    if request.url.path.endswith("rechercheOffre"):
        body = json.loads(request.content)
        apec_calls["search"].append(body)
        assert body["motsCles"] == "Marketing Automation" and body["pagination"]["range"] == 50
        return httpx.Response(200, json={"totalCount": 3, "resultats": [
            {"numeroOffre": "179000001W", "intitule": "Chef de projet CRM F/H", "nomCommercial": "ACME",
             "lieuTexte": "Paris 09 - 75", "datePublication": recent, "texteOffre": "Court résumé"},
            {"numeroOffre": "179000002W", "intitule": "Ancienne offre", "lieuTexte": "Lyon 03 - 69",
             "datePublication": old},
            {"numeroOffre": "179000003W", "intitule": "Data marketing NY", "lieuTexte": "New York, United States",
             "datePublication": recent},
        ]})
    apec_calls["detail"].append(request.url.params["numeroOffre"])
    return httpx.Response(200, json={"texteHtml": "<p>Missions : <b>Marketo</b> et CRM.</p>" + "<p>Texte long.</p>" * 40,
                                     "texteHtmlProfil": "<ul><li>Bac+5</li><li>Anglais</li></ul>",
                                     "libelleTypeContrat": "CDI"})


apec.REQUEST_GAP = 0
http = httpx.Client(transport=httpx.MockTransport(apec_handler))
st = apec.run_apec_discovery(cfg={**CFG, "apec": {"enabled": True, "results_per_query": 50}}, http=http, conn=conn)
print("APEC stats", st)
assert st["new"] == 1 and st["filtered"] == 2 and st["details"] == 1, st
r = dict(conn.execute("SELECT * FROM jobs WHERE site='apec'").fetchone())
assert r["url"].endswith("/detail-offre/179000001W") and r["location"] == "Paris 09 - 75, France"
assert "Contrat : CDI" in r["full_description"] and "- Bac+5" in r["full_description"] and "<" not in r["full_description"]
# second run: duplicate, no second detail call
st2 = apec.run_apec_discovery(cfg={**CFG, "apec": {"enabled": True, "results_per_query": 50}}, http=http, conn=conn)
assert st2["new"] == 0 and st2["existing"] == 1 and apec_calls["detail"] == ["179000001W"], (st2, apec_calls)
# blocked -> stops with an error, no crash
blocked = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(403, text="Forbidden")))
st3 = apec.run_apec_discovery(cfg=CFG, http=blocked, conn=conn)
assert st3["errors"] == 1, st3
# disabled
assert apec.run_apec_discovery(cfg={**CFG, "apec": {"enabled": False}}, conn=conn)["queries"] == 0
print("APEC OK")

# ---------------- pipeline --only ----------------
from applypilot.pipeline import parse_discover_only  # noqa: E402
assert parse_discover_only("francetravail,apec") == ["francetravail", "apec"]
assert parse_discover_only(["apec", "jobspy"]) == ["jobspy", "apec"]
print("ALL OK")

# anti-bot captcha -> blocked, stops immediately; no config block -> disabled
cap = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(
    403, json={"url": "https://geo.captcha-delivery.com/captcha/?initialCid=x"})))
st4 = apec.run_apec_discovery(cfg=CFG, http=cap, conn=conn)
assert st4.get("blocked") and st4["queries"] == 1, st4
assert apec.run_apec_discovery(cfg={"queries": CFG["queries"]}, conn=conn).get("disabled")
print("APEC captcha/disabled OK")
