"""Offline end-to-end test of client mode (mock LLM, temp folders, no network).

Part A (operator process): upload through the dashboard API -> client folder created.
Part B (client process, APPLYPILOT_DIR=client folder): filters, scoring (mock), priority,
fixed-resume tailoring, apply queue order and apply prompt.
"""
import base64
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from _common import SRC, sample_pdf

PART = sys.argv[1] if len(sys.argv) > 1 else "A"

if PART == "A":
    root = Path(tempfile.mkdtemp())
    operator = root / "operator"; operator.mkdir()
    (operator / "api_keys.env").write_text("GEMINI_API_KEY=AIzaTEST\nLLM_MODEL=gemini-x\nGMAIL_APP_PASSWORD=secret\n")
    os.environ["APPLYPILOT_DIR"] = str(operator)
    os.environ["HOME"] = str(root)                      # CLIENTS_ROOT = ~/ApplyPilot-clients
    sys.path.insert(0, SRC)

    from applypilot import client_setup
    DRAFT = {
        "full_name": "Jeanne Martin", "email": "jeanne.from.cv@example.com", "phone": "+33 6 11 22 33 44",
        "linkedin_url": "linkedin.com/in/jmartin", "city": "Paris", "country": "France",
        "current_title": "Chef de projet marketing", "years_of_experience": 6, "education_level": "Master",
        "languages": [{"language": "Français", "level": "natif"}, {"language": "Anglais", "level": "C1"}],
        "skills": {"tools_and_technologies": ["Salesforce", "Excel"], "methods_and_domains": ["CRM", "Marketing B2B"],
                   "certifications": []},
        "candidate_summary": "Chef de projet marketing B2B, 6 ans",
        "target_roles": ["Chef de projet marketing", "CRM Manager"], "transferable_roles": ["Product Marketing Manager"],
        "keywords": {"en": ["Marketing Project Manager", "CRM Manager", "B2B Marketing"],
                     "fr": ["Chef de projet marketing", "Responsable CRM", "Marketing B2B", "CRM Manager"]},
    }

    class FakeLLM:
        def chat(self, messages, max_tokens=0, temperature=0):
            assert "RESUME:" in messages[0]["content"]
            return "```json\n" + json.dumps(DRAFT, ensure_ascii=False) + "\n```"

    _orig = client_setup.draft_from_resume
    client_setup.draft_from_resume = lambda text, llm=None: _orig(text, llm=FakeLLM())

    import openpyxl
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["Entreprise", "Classement Fortune Global 500", "Autres noms"])
    ws.append(["TotalEnergies", 21, "Total"]); ws.append(["AXA", 46, ""]); ws.append(["L'Oréal", 390, ""])
    ws.append(["BNP Paribas", 38, "BNP"]); ws.append(["", "", ""])
    buf = io.BytesIO(); wb.save(buf)
    pdf = sample_pdf()

    from fastapi.testclient import TestClient
    from applypilot.web.server import app
    tc = TestClient(app)
    body = {"name": "Jeanne Martin", "resume_b64": "data:application/pdf;base64," + base64.b64encode(pdf).decode(),
            "companies_b64": base64.b64encode(buf.getvalue()).decode(), "companies_filename": "liste.xlsx",
            "locations": "Paris, France\nLyon\nAllemagne", "salary_min": "50000", "salary_max": "65000",
            "facts": {"email": "jeanne@client.fr", "salutation": "Mme", "work_authorization": "EU citizen",
                      "require_sponsorship": "No", "earliest_start_date": "immediately"}}
    r = tc.post("/api/clients", json=body)
    assert r.status_code == 200, r.text
    res = r.json(); print("created:", res["slug"], res["companies"], res["ranked"], res["locations"])
    print("queries:", res["queries"]); print("missing:", res["missing_facts"])
    assert res["slug"] == "jeanne-martin" and res["companies"] == 4 and res["ranked"] == 4
    assert res["locations"] == ["Paris, France", "Lyon, France", "Germany"]
    assert res["queries"][:2] == ["Chef de projet marketing", "Marketing Project Manager"]
    assert res["missing_facts"] == [], res["missing_facts"]
    assert res["keys_copied"] == ["GEMINI_API_KEY", "LLM_MODEL"]             # Gmail password NOT copied
    folder = Path(res["folder"])
    prof = json.loads((folder / "profile.json").read_text())
    assert prof["personal"]["email"] == "jeanne@client.fr"                    # form overrides the resume
    assert prof["resume_mode"] == "fixed" and prof["compensation"]["salary_expectation"] == "50000"
    tr = [r.lower() for r in prof["scoring"]["target_roles"]]
    assert all(q.lower() in tr for q in res["queries"]), tr           # keywords drive scoring
    import yaml
    s = yaml.safe_load((folder / "searches.yaml").read_text())
    from applypilot.client import search_queries, francetravail_departements
    names = [q["query"] for q in search_queries(s)]
    assert len(names) == 4 and not set(names) & set(res["queries"]), names
    assert francetravail_departements(s) == ["75", "92", "93", "94", "69"]
    assert s["client"]["companies_only"] and s["client"]["locations"] == ["Paris", "Lyon", "Germany"]
    assert all(q["tier"] == 1 for q in s["queries"]) and s["client"]["search_by"] == "company" and s["locations"][2]["country_indeed"] == "germany"
    assert "La Défense" in s["location_accept"] and (folder / "resume_fixed.pdf").read_bytes() == pdf

    # errors are clear and create nothing
    bad = dict(body, name="Bad Client", resume_b64=base64.b64encode(b"not a pdf").decode())
    r = tc.post("/api/clients", json=bad); assert r.status_code == 400 and "PDF" in r.json()["detail"], r.text
    r = tc.post("/api/clients", json=body); assert r.status_code == 400 and "already exists" in r.json()["detail"]
    lst = tc.get("/api/clients").json(); assert [c["slug"] for c in lst["items"]] == ["jeanne-martin"]
    # CSV without header, "rank;name" order
    comp = client_setup.parse_company_list("21;TotalEnergies\n46;AXA\n".encode(), "l.csv")
    assert comp == [{"name": "TotalEnergies", "rank": 21}, {"name": "AXA", "rank": 46}], comp
    print("Part A OK")
    env = {**os.environ, "APPLYPILOT_DIR": str(folder)}
    sys.exit(subprocess.call([sys.executable, __file__, "B"], env=env))

# ── Part B: inside the client's folder ───────────────────────────────────────
sys.path.insert(0, SRC)
from applypilot import config  # noqa: E402
from applypilot.database import init_db, get_connection  # noqa: E402
init_db()
conn = get_connection()
DESC = "Mission marketing B2B et CRM Salesforce, pilotage de projets. " * 10
jobs = [  # url, company, location, salary
    ("u-axa-lyon", "AXA France", "Lyon, France", "€55,000-€60,000/yearly"),
    ("u-total-paris", "TotalEnergies SE", "Paris, Île-de-France, France", None),
    ("u-total-low", "TotalEnergies", "Paris, France", "€35,000-€40,000/yearly"),      # below floor
    ("u-capgemini", "Capgemini", "Paris, France", "€70,000/yearly"),                 # not on list
    ("u-loreal-de", "L'Oréal Deutschland GmbH", "Düsseldorf, Germany", None),
    ("u-bnp-paris", "BNP Paribas", "Paris, France", "€52,000-€58,000/yearly"),
]
for url, comp, loc, sal in jobs:
    conn.execute("INSERT INTO jobs (url, title, company, location, salary, site, strategy, discovered_at, full_description, "
                 "application_url, detail_scraped_at) VALUES (?, 'Chef de projet marketing', ?, ?, ?, 'linkedin', 'jobspy', "
                 "'2026-12-08', ?, ?, '2026-12-08')", (url, comp, loc, sal, DESC, "https://x.test/" + url))
conn.commit()

from applypilot.scoring import scorer  # noqa: E402
scores = {"u-axa-lyon": 7, "u-total-paris": 6, "u-loreal-de": 8, "u-bnp-paris": 9}
called = []
def fake_score(resume, job):
    called.append(job["url"]); return {"score": scores[job["url"]], "keywords": "CRM", "reasoning": "ok"}
scorer.score_job = fake_score
scorer.run_scoring()
assert sorted(called) == sorted(scores), called                    # excluded postings never reach the LLM
ex = dict(conn.execute("SELECT url, score_reasoning FROM jobs WHERE score_reasoning LIKE 'EXCLUDED%'").fetchall())
assert set(ex) == {"u-total-low", "u-capgemini"}, ex
print("excluded:", {k: v[:70] for k, v in ex.items()})

from applypilot.scoring.tailor import run_tailoring  # noqa: E402
res = run_tailoring(min_score=6)
assert res["fixed"] and res["approved"] == 4, res
paths = {r[0] for r in conn.execute("SELECT tailored_resume_path FROM jobs WHERE tailored_resume_path IS NOT NULL")}
assert paths == {str(config.APP_DIR / "resume_fixed.txt")}, paths

from applypilot.apply import launcher  # noqa: E402
from applypilot.client import compute_priority, explain_priority  # noqa: E402
compute_priority()
order = [r[0] for r in conn.execute("SELECT url FROM jobs WHERE priority_rank IS NOT NULL ORDER BY priority_rank")]
print("priority:", order)
for u in order:
    print("  ", u, explain_priority(conn.execute("SELECT priority_rank FROM jobs WHERE url=?", (u,)).fetchone()[0]))
assert order == ["u-total-paris", "u-bnp-paris", "u-axa-lyon", "u-loreal-de"], order
job = launcher.acquire_job(min_score=6)
assert job["url"] == "u-total-paris", job["url"]                    # apply queue follows priority

from applypilot.apply import prompt  # noqa: E402
p = prompt.build_prompt(job=job, tailored_resume="CV", dest_dir=config.APP_DIR / "w", review_mode=True)
assert "NONE. This candidate applies with his own resume only" in p
assert "RESULT:FAILED:not_on_company_site" in p and "official careers site" in p

# LinkedIn Easy Apply posting (no employer link) goes last even for the top-ranked company
from applypilot.client import needs_board_account  # noqa: E402
assert needs_board_account("https://www.linkedin.com/jobs/view/1", None)
assert needs_board_account("https://www.linkedin.com/jobs/view/1", "https://www.linkedin.com/jobs/view/1")
assert not needs_board_account("https://www.linkedin.com/jobs/view/1", "https://group.bnpparibas/careers/1")
assert not needs_board_account("https://fr.indeed.com/viewjob?jk=1", None)
conn.execute("INSERT INTO jobs (url, title, company, location, salary, site, strategy, discovered_at, full_description, "
             "detail_scraped_at, fit_score, tailored_resume_path) VALUES ('https://www.linkedin.com/jobs/view/9', "
             "'Chef de projet', 'TotalEnergies', 'Paris, France', '55000', 'linkedin', 'jobspy', '2026-12-08', ?, "
             "'2026-12-08', 9, 'x')", (DESC,))
conn.commit(); compute_priority()
order2 = [r[0] for r in conn.execute("SELECT url FROM jobs WHERE priority_rank IS NOT NULL AND apply_status IS NULL ORDER BY priority_rank")]
assert order2[-1] == "https://www.linkedin.com/jobs/view/9", order2
r9 = conn.execute("SELECT priority_rank FROM jobs WHERE url like '%view/9'").fetchone()[0]
assert "LinkedIn only" in explain_priority(r9) and explain_priority(r9).startswith("company rank 21"), explain_priority(r9)
launcher.mark_result("https://www.linkedin.com/jobs/view/9", "manual", "not_on_company_site: x")
assert conn.execute("SELECT apply_status FROM jobs WHERE url like '%view/9'").fetchone()[0] == "manual"
print("LinkedIn-only fallback OK")
staged = list((config.APP_DIR / "w").glob("*_Resume.pdf"))
assert len(staged) == 1 and staged[0].read_bytes() == (config.APP_DIR / "resume_fixed.pdf").read_bytes()
print("staged upload:", staged[0].name, "(identical to the client's PDF)")
print("Part B OK")


# ── company-name search (client list mode) ───────────────────────────────────
def check_company_search():
    from applypilot.client import search_queries, francetravail_departements
    comps = [{"name": "L'Oréal", "rank": 300}, {"name": "TotalEnergies", "rank": 20}, {"name": "l'oréal"}]
    base = {"queries": [{"query": "data analyst", "tier": 1}],
            "client": {"companies": comps, "companies_only": True},
            "locations": [{"location": "Paris, France", "country_indeed": "france"},
                          {"location": "Lyon, France", "country_indeed": "france"},
                          {"location": "Berlin, Germany", "country_indeed": "germany"}]}
    q = search_queries(base)
    assert [x["query"] for x in q] == ["L'Oréal", "TotalEnergies"], q
    assert francetravail_departements(base) == ["75", "92", "93", "94", "69"]
    kw = dict(base, client=dict(base["client"], search_by="keywords"))
    assert [x["query"] for x in search_queries(kw)] == ["data analyst"]
    assert search_queries({"queries": [{"query": "x", "tier": 1}]}) == [{"query": "x", "tier": 1}]
    assert francetravail_departements({"queries": []}) is None
    fr = dict(base, locations=[{"location": "France", "country_indeed": "france"}])
    assert francetravail_departements(fr) == []
    de = dict(base, locations=[{"location": "Berlin, Germany", "country_indeed": "germany"}])
    assert francetravail_departements(de) is False
    # France Travail run: queries are company names, no FR location -> skipped
    from applypilot.discovery import francetravail as ftm
    class FakeClient:
        def __init__(self): self.calls = []
        def search(self, params):
            self.calls.append(params); return [], 0
    fc = FakeClient()
    st = ftm.run_francetravail_discovery(de, fc, conn=None)
    assert st["queries"] == 0 and fc.calls == []
    print("company search OK")


check_company_search()
