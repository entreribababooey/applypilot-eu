"""Your own search with the steps of a client's (`applypilot my ...`): same tools, but no list of employers,
first jobs welcome, and nothing of a client's criteria."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(tempfile.mkdtemp())
folder = root / "ApplyPilot"
folder.mkdir()
os.environ.update(HOME=str(root), APPLYPILOT_DIR=str(folder))

import _common  # noqa: E402,F401  (import path)
import openpyxl  # noqa: E402
import yaml  # noqa: E402

from applypilot import client_export as ce  # noqa: E402
from applypilot.client import (  # noqa: E402
    apply_client_filters, client_settings, excluded_title, experience_required, francetravail_departements,
    search_queries,
)
from applypilot.database import init_db  # noqa: E402
from applypilot.discovery import careers  # noqa: E402
from applypilot.scoring.scorer import build_score_prompt  # noqa: E402

SEARCHES = """# my notes stay here
queries:
  - {query: Data Marketing, tier: 1}
  - {query: Chargé de projet CRM, tier: 1}
  - {query: Consultant data junior, tier: 2}
locations:
  - {location: "Paris, France", label: paris, country_indeed: france}
  - {location: "Lyon, France", label: lyon, country_indeed: france}
  - {location: "France", remote: true, label: remote, country_indeed: france}
"""
PROFILE = {"personal": {"full_name": "Jeanne Martin"}, "experience": {"years_of_experience_total": "0"},
           "scoring": {"target_roles": ["Data Marketing"]}}
(folder / "searches.yaml").write_text(SEARCHES, encoding="utf-8")
(folder / "profile.json").write_text(json.dumps(PROFILE), encoding="utf-8")


def applypilot(*args, where=folder):
    return subprocess.run([sys.executable, "-m", "applypilot.cli", *args], capture_output=True, text=True,
                          env={**os.environ, "APPLYPILOT_DIR": str(where), "PYTHONPATH": os.pathsep.join(sys.path)})


# ── setup ──
got = applypilot("my", "run")
assert got.returncode == 1 and "my setup" in got.stdout, (got.stdout, got.stderr)
before = build_score_prompt(PROFILE)
got = applypilot("my", "setup")
assert got.returncode == 0 and "设置好了" in got.stdout and "5 年以上" in got.stdout, (got.stdout, got.stderr)
text = (folder / "searches.yaml").read_text(encoding="utf-8")
assert text.startswith(SEARCHES), text                                                # comments and keywords untouched
assert [p.read_text(encoding="utf-8") for p in (folder / "backups").iterdir()] == [SEARCHES]
cfg = yaml.safe_load(text)
s = client_settings(cfg)
assert s["countries"] == ["France"] and s["locations"] == ["Paris", "Lyon"] and s["experience_years"] == [0, 4], s
assert not {"salary_min", "companies", "min_employees"} & set(s), s
got = applypilot("my", "setup")
assert got.returncode == 0 and "没有改动" in got.stdout and (folder / "searches.yaml").read_text(encoding="utf-8") == text
client = root / "ApplyPilot-clients" / "someone"
client.mkdir(parents=True)
(client / "profile.json").write_text("{}", encoding="utf-8")
(client / "searches.yaml").write_text(SEARCHES, encoding="utf-8")
got = applypilot("my", "setup", where=client)
assert got.returncode == 1 and (client / "searches.yaml").read_text(encoding="utf-8") == SEARCHES, got.stdout

# ── same keywords on the job boards; the AI keeps the rules of the profile ──
assert [q["query"] for q in search_queries(cfg)] == ["Data Marketing", "Chargé de projet CRM", "Consultant data junior"]
assert set(francetravail_departements(cfg)) == {"75", "92", "93", "94", "69"}         # not the whole of France
assert build_score_prompt(PROFILE) == before

# ── titles ──
for t in ("Stage - Marketing digital", "Marketing Digital - Stage", "Chargé CRM (stage de 6 mois)", "Alternance CRM",
          "Marketing Intern", "Head of CRM", "Directrice Marketing", "VP Growth"):
    assert excluded_title(t, s), t
for t in ("VIE - Digital Marketing", "Marketing Graduate Program", "Chargé(e) de marketing junior", "CRM Manager",
          "Assistant(e) du directeur marketing", "International Marketing Specialist", "Early-Stage Growth Marketer"):
    assert not excluded_title(t, s), t
assert excluded_title("VIE - Digital Marketing", {}) and not excluded_title("Head of CRM", {})      # a client, as before

# ── years ──
Y = experience_required
assert Y("Vous avez jusqu’à 5 ans d'expérience en marketing.") is None and Y("Up to 5 years of experience") is None
assert Y("Votre expérience : 5 ans maximum") is None
assert Y("De formation Bac+5 (5 ans d'études supérieures), première expérience en CRM") is None
assert Y("Vous justifiez de 5 ans d'expérience en CRM.") == (5, None) and Y("2 à 5 ans d'expérience") == (2, 5)

# ── the rules on postings ──
conn = init_db()
LI = "https://www.linkedin.com/jobs/view/"
LONG = "Vous pilotez les campagnes CRM et le marketing automation. " * 30


def add(url, title, company, location="Paris, Île-de-France, France", fit=None, desc=LONG, app=None):
    conn.execute("INSERT INTO jobs (url, title, company, location, site, fit_score, score_reasoning, full_description, "
                 "application_url) VALUES (?, ?, ?, ?, 'x', ?, ?, ?, ?)",
                 (url, title, company, location, fit, fit and "CRM\nGood match", desc, app))
    conn.commit()


SIX = LONG + "Vous justifiez de 6 ans d'expérience en marketing."
add(LI + "1000001", "Consultant Data Marketing Junior", "Petite Agence", fit=9)       # not a listed employer: stays
add(LI + "1000002", "Consultant CRM", "Accenture", fit=7)                             # nor are agencies left out
add(LI + "1000003", "Chargé CRM", "Exemple SA", desc=SIX)
add(LI + "1000004", "Chargé CRM", "Autre SA", desc=SIX, fit=7)                        # read by the AI: its view stands
add(LI + "1000005", "Chargé CRM", "Loin SA", location="Berlin, Germany")
add(LI + "1000006", "Stage CRM", "Exemple SA")
add(LI + "1000007", "Chargé CRM", "Nouvelle SA")
apply_client_filters(conn)
out = {r[0][-1] for r in conn.execute("SELECT url FROM jobs WHERE score_reasoning LIKE 'EXCLUDED%'")}
assert out == {"3", "5", "6"}, out

# ── career sites: two wide searches, titles of the field only ──
seen = {}


class FakeSites:
    def __init__(self, *a, **k): pass
    def usable(self, site): return True
    def not_on_workday(self): return [{"name": "Accenture", "base_url": "https://x.test"}]
    def on_workday(self): return []
    def done(self, site, sign): return False
    def mark(self, site, sign): pass
    def save(self): pass


def fake_search(sites, site, queries, terms, settings, known):
    seen.update(name=site["name"], queries=queries, terms=terms)
    return [{"url": "https://x.test/1", "title": "Chef de projet CRM", "company": site["name"], "country": "France",
             "location": "Paris", "description": LONG}], True


careers.Sites, careers.search_other = FakeSites, fake_search
assert careers.run_careers_discovery(conn)["new"] == 1
assert seen["queries"] == ["marketing", "crm"], seen
for t in ("Chef de projet CRM (H/F)", "Chargé(e) de webmarketing", "Growth Specialist"):
    assert careers.in_field(t, seen["terms"]), t
for t in ("Data Engineer", "Chef de projet BTP", "Consultant junior SAP", "Business Analyst"):
    assert not careers.in_field(t, seen["terms"]), t


# ── the list, then "applied" ──
def opened(url, title):
    return {"url": url, "status": 200, "text": f"{title} Postuler", "heads": title, "h1": title, "apply": True, "offsite": ""}


NONE = lambda *a: {"status": "unknown"}
add("https://agence.test/jobs/1", "Consultant Data Marketing Junior (H/F)", "Petite Agence", fit=9)
got = ce.export(6, conn=conn, open_page=opened, careers=NONE)
assert [(i["fit_score"], i["company"], i["link"]) for i in got["ready"]] == [
    (9, "Petite Agence", "https://agence.test/jobs/1"), (7, "Accenture", LI + "1000002"), (7, "Autre SA", LI + "1000004")], got
assert got["file"].parent == folder / "exports" and openpyxl.load_workbook(got["file"]).active.max_row == 4
got = applypilot("my", "applied", "https://agence.test/jobs/1")
assert got.returncode == 0 and "已投" in got.stdout, (got.stdout, got.stderr)
add(LI + "1000009", "Consultant Data Marketing Junior", "Petite Agence", fit=9)       # posted again elsewhere
got = ce.export(6, conn=conn, open_page=opened, careers=NONE)
assert [i["company"] for i in got["ready"]] == ["Accenture", "Autre SA"], got["ready"]
assert applypilot("my", "applied", "https://agence.test/none").returncode == 1
got = applypilot("my", "link", LI + "1000002", "--closed")
assert got.returncode == 0 and "已关闭" in got.stdout, (got.stdout, got.stderr)
got = ce.export(6, conn=conn, open_page=opened, careers=NONE)
assert [i["company"] for i in got["ready"]] == ["Autre SA"], got["ready"]

# ── my own limits: the whole country, pay, company size ──
from applypilot.client import client_settings as now_set, salary_in_text  # noqa: E402
from applypilot.scoring import scorer  # noqa: E402

for t, pay in (("Entre 2100 et 2300€ brut/mois sur 13 mois", "2100 et 2300€ par mois"), ("Salaire : 35-40K€", "35-40K€"),
               ("Rémunération : 42 000 € à 50 000 € brut annuel sur 12 mois", "42 000 € à 50 000 €"),
               ("un budget de 10 000 à 20 000 €", None), ("à partir de 2600€ brut", None), ("35 à 40 h, salaire motivant", None)):
    assert salary_in_text(t) == pay, (t, salary_in_text(t))
for bad in (["--country", "Lyon"], ["--salary", "beaucoup"]):
    got = applypilot("my", "rules", *bad)
    assert got.returncode == 1 and "没有改动" in got.stdout, (got.stdout, got.stderr)

conn.execute("DELETE FROM jobs")
PAY = LONG + "Rémunération : de {} brut par mois."
add(LI + "2000001", "Chargé CRM", "Petite SA", fit=8, desc=PAY.format("2 200 € à 3 000 €"))        # 39,000 at most
add(LI + "2000002", "Chef de projet CRM", "Bonne SA", fit=8, desc=PAY.format("3 000 € à 3 300 €"))  # 42,900 with a 13th month
add(LI + "2000003", "Consultant CRM", "Mini SA", fit=9)
add(LI + "2000004", "Consultant CRM", "AXA France", fit=7)                             # on the built-in list: large
add(LI + "2000005", "Responsable emailing", "Mystère SA", fit=8)
for n, city in enumerate(("Paris", "Lyon", "Nantes")):
    add(LI + f"200001{n}", "Marketing Operations", "Grande SA", location=f"{city}, France", fit=8)
conn.execute("UPDATE jobs SET company_employees = '51 to 200' WHERE company IN ('Mini SA', 'AXA France')")
conn.commit()
got = applypilot("my", "rules", "--country", "France", "--salary", "42k-55k", "--min-employees", "1000")
assert got.returncode == 0 and "42,000–55,000" in got.stdout and "1,000 人以上" in got.stdout, (got.stdout, got.stderr)
assert "2 个不符合新条件，5 个下次运行时重新打分" in got.stdout, got.stdout
s = now_set()
cfg = yaml.safe_load((folder / "searches.yaml").read_text(encoding="utf-8"))
assert [(p["location"], bool(p.get("whole_country"))) for p in cfg["locations"]] == [
    ("France", True), ("Paris, France", False), ("Lyon, France", False)], cfg["locations"]
assert (s["countries"], s["locations"], s["salary_min"], s["salary_max"], s["min_employees"], s["level"]) == (
    ["France"], [], 42000, 55000, 1000, "junior"), s
assert francetravail_departements(cfg) == []                                          # now the whole of France
profile = json.loads((folder / "profile.json").read_text(encoding="utf-8"))
assert "equally good" in profile["scoring"]["location_note"] and profile["compensation"]["salary_range_max"] == "55000"

# the AI is told the employer's name, reads the end of a long posting, and gives the headcount with the score
asked = []
SIZES = {"Bonne SA": "4000", "Grande SA": "12000", "Mystère SA": "unknown"}


class FakeModel:
    def chat(self, messages, **kw):
        asked.append(messages)
        name = messages[1]["content"].split("COMPANY: ")[1].splitlines()[0]
        return f"SCORE: 8\nKEYWORDS: CRM\nREASONING: Good match.\nEMPLOYEES: {SIZES[name]}"


conn.execute("UPDATE jobs SET full_description = full_description || ? || 'LAST LINE' WHERE company = 'Bonne SA'", (LONG * 4,))
conn.commit()
(folder / "resume.txt").write_text("Jeanne Martin", encoding="utf-8")
scorer.get_client = lambda: FakeModel()
assert scorer.run_scoring()["scored"] == 5
assert "EMPLOYEES:" in asked[0][0]["content"] and any("LAST LINE" in m[1]["content"] for m in asked)
got = ce.export(6, conn=conn, open_page=opened, careers=NONE)
ready = {i["company"]: i for i in got["ready"]}
assert set(ready) == {"Bonne SA", "Grande SA", "AXA France"} and ready["Bonne SA"]["salary"] == "3 000 € à 3 300 € par mois", got
assert ready["Grande SA"]["location"] == "Paris, France / Lyon, France / Nantes, France"
assert [(i["company"], "多少人" in i["note"]) for i in got["check"]] == [("Mystère SA", True)], got["check"]
sheet = openpyxl.load_workbook(got["file"]).active
assert "12000" in [sheet.cell(r, 3).value for r in range(2, 5)] and "公司人数" in sheet.cell(1, 3).value
got = applypilot("my", "link", LI + "2000005")                                        # seen by hand: it is large enough
assert [i["company"] for i in ce.export(6, conn=conn, open_page=opened, careers=NONE)["check"]] == []
got = applypilot("my", "rules", "--min-employees", "1000")                             # again: nothing is paid for twice
assert "0 个不符合新条件，0 个下次运行时重新打分" in got.stdout, got.stdout

# a run without credit: the postings are not lost, the next run scores them; old failures stay as they are
from applypilot.own_search import retry_failed  # noqa: E402


class NoCredit:
    def chat(self, messages, **kw):
        raise RuntimeError("429 credit used up")


conn.execute("UPDATE jobs SET fit_score = NULL, score_reasoning = NULL, scored_at = NULL WHERE company = 'Bonne SA'")
conn.execute("UPDATE jobs SET fit_score = 0, score_reasoning = ' LLM error: x', scored_at = '2026-01-01T00:00:00+00:00' "
             "WHERE company = 'AXA France'")
conn.commit()
scorer.get_client = lambda: NoCredit()
assert scorer.run_scoring()["errors"] == 1
assert retry_failed(conn) == 1 and retry_failed(conn) == 0
scorer.get_client = lambda: FakeModel()
assert scorer.run_scoring()["scored"] == 1
assert "Bonne SA" in [i["company"] for i in ce.export(6, conn=conn, open_page=opened, careers=NONE)["ready"]]
print("own_search ok")
