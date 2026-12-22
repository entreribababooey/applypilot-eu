"""Offline tests for `applypilot add` (manual job import)."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from _common import REPO, RESUME_LINES, SRC

tmp = Path(tempfile.mkdtemp())
shutil.copy(REPO / "examples" / "profile.example.json", tmp / "profile.json")
shutil.copy(REPO / "examples" / "searches.example.yaml", tmp / "searches.yaml")
(tmp / "resume.txt").write_text("\n".join(RESUME_LINES), encoding="utf-8")
env = {**os.environ, "APPLYPILOT_DIR": str(tmp), "GEMINI_API_KEY": "", "OPENAI_API_KEY": "", "PYTHONPATH": SRC}
AP = [sys.executable, "-m", "applypilot.cli"]
DESC = ("Au sein de l'équipe marketing, vous pilotez les campagnes emailing sur Marketo, "
        "suivez les KPI et fiabilisez la base de contacts B2B. CDI basé à Paris, anglais courant. ") * 3


def run(*args, stdin=None):
    p = subprocess.run([*AP, *args], input=stdin, capture_output=True, text=True, env=env)
    return p.returncode, (p.stdout + p.stderr)


url = "https://emlyon.jobteaser.com/fr/job-offers/12345-chargee-crm?utm_source=mail&ref=alert&lang=fr"

# 1. add with description from stdin (like `pbpaste | applypilot add URL --stdin`)
code, out = run("add", url, "--title", "Chargée CRM", "--company", "ACME", "--location", "Paris, France",
                "--stdin", stdin=DESC)
print(out.strip()); assert code == 0 and "Added (jobteaser)" in out, out
assert "utm_source" not in out and "lang=fr" in out           # tracking stripped, real params kept

# 2. same URL again -> already there, no duplicate row
code, out = run("add", url + "&utm_medium=x")
print(out.strip()); assert code == 0 and "Already in the database" in out

# 3. URL only (page behind login) -> added, not enriched, hint printed
code, out = run("add", "https://careers.acme-group.com/job/987")
print(out.strip()); assert code == 0 and "Added (acme-group)" in out and "pbpaste" in out

# 4. then complete it with a description from a file
f = tmp / "offer.txt"; f.write_text(DESC, encoding="utf-8")
code, out = run("add", "https://careers.acme-group.com/job/987", "--file", str(f))
print(out.strip()); assert code == 0 and "Description added" in out

# 5. bad input
code, out = run("add", "emlyon.jobteaser.com/offre"); assert code == 1 and "not a web address" in out
code, out = run("add", "https://x.com/j/1", "--stdin", stdin="trop court"); assert code == 1 and "only 10 characters" in out
print("errors OK")

# 6. --score without a working model fails cleanly (no network here) and saves nothing
code, out = run("add", "https://www.welcometothejungle.com/fr/companies/acme/jobs/data-marketing", "--stdin", "--score", stdin=DESC)
print(out.strip()[-200:]); assert code == 1 and ("Scoring failed" in out or "Not scored" in out or "Error" in out)

# DB checks
os.environ["APPLYPILOT_DIR"] = str(tmp)
import sqlite3  # noqa: E402
db = sqlite3.connect(next(tmp.glob("*.db"))); db.row_factory = sqlite3.Row
rows = {r["url"]: dict(r) for r in db.execute("SELECT * FROM jobs")}
assert len(rows) == 3, list(rows)
jt = rows["https://emlyon.jobteaser.com/fr/job-offers/12345-chargee-crm?lang=fr"]
assert jt["site"] == "jobteaser" and jt["strategy"] == "manual" and jt["title"] == "Chargée CRM"
assert jt["full_description"].startswith("Entreprise : ACME\nLieu : Paris, France") and jt["detail_scraped_at"]
assert rows["https://careers.acme-group.com/job/987"]["full_description"]
wttj = rows["https://www.welcometothejungle.com/fr/companies/acme/jobs/data-marketing"]
assert wttj["site"] == "WelcomeToTheJungle" and wttj["fit_score"] is None      # failed score not saved

# 7. score_one with a stub model saves the score
from applypilot import manual  # noqa: E402
res = manual.score_one(jt["url"], conn=db, scorer=lambda resume, job: {"score": 8, "keywords": "Marketo, CRM",
                                                                       "reasoning": "Direct target role."})
assert res["score"] == 8
assert db.execute("SELECT fit_score FROM jobs WHERE url=?", (jt["url"],)).fetchone()[0] == 8
zero = manual.score_one(wttj["url"], conn=db, scorer=lambda r, j: {"score": 0, "keywords": "", "reasoning": "LLM error"})
assert db.execute("SELECT fit_score FROM jobs WHERE url=?", (wttj["url"],)).fetchone()[0] is None
print("ALL OK")
