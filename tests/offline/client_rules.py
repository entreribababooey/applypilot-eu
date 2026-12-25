"""`applypilot client set`: a changed rule brings back the postings that the old one excluded."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(tempfile.mkdtemp())
folder = root / "ApplyPilot-clients" / "jeanne-martin"
folder.mkdir(parents=True)
os.environ.update(HOME=str(root), APPLYPILOT_DIR=str(folder), COLUMNS="200")

import _common  # noqa: E402,F401  (import path)

from applypilot.client import apply_client_filters  # noqa: E402
from applypilot.database import init_db  # noqa: E402

(folder / "searches.yaml").write_text("""
queries:
  - {query: Global Marketing Director, tier: 1}
client:
  company_preset: global500_euronext100
  companies_only: true
  salary_min: 95000
  experience_years: [7, 8]
  countries: [Switzerland, Ireland]
  search_by: keywords
""", encoding="utf-8")
(folder / "profile.json").write_text(json.dumps({"personal": {"full_name": "Jeanne Martin"},
                                                 "experience": {"years_of_experience_total": "9"}}), encoding="utf-8")
conn = init_db()
TEXT = "Lead the global marketing team. You bring at least {} years of experience in marketing. " + "We are a large employer. " * 20
ROWS = [("ten", "Roche", "Basel", 10, None, None), ("thirteen", "Nestlé", "Vevey, Switzerland", 13, None, None),
        ("fifteen", "UBS", "Zurich", 15, None, None), ("japan", "Roche", "Tokyo", 8, None, None),
        ("marked", "Novartis", "Basel", 8, 3, "crm\nAsks for 10-12 years, above the target band."),
        ("junior", "Novartis", "Basel", 8, 3, "crm\nA coordinator role, 2 years."),
        ("good", "Novartis", "Basel", 8, 8, "crm\nStrong match, a decade of CRM is a plus.")]
for u, c, loc, years, score, why in ROWS:
    conn.execute("INSERT INTO jobs (url, title, company, location, site, full_description, fit_score, score_reasoning) "
                 "VALUES (?, 'Marketing Director', ?, ?, 'x', ?, ?, ?)", (u, c, loc, TEXT.format(years), score, why))
conn.commit()
apply_client_filters(conn)


def state():
    return {u: (s, (w or "")[:8]) for u, s, w in conn.execute("SELECT url, fit_score, score_reasoning FROM jobs")}


assert {u for u, (s, w) in state().items() if w == "EXCLUDED"} == {"ten", "thirteen", "fifteen", "japan"}


def applypilot(*args):
    return subprocess.run([sys.executable, "-m", "applypilot.cli", *args], capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})


got = applypilot("client", "set", "jeanne-martin", "experience_years", "7-13")
assert got.returncode == 0 and "[7, 13]" in got.stdout, (got.stdout, got.stderr)
assert "2 postings are no longer excluded, 1 more are to be scored again" in got.stdout, got.stdout
now = state()
assert {u for u, (s, w) in now.items() if s is None} == {"ten", "thirteen", "marked"}, now     # wait for `score`
assert {u for u, (s, w) in now.items() if w == "EXCLUDED"} == {"fifteen", "japan"}, now
assert now["junior"][0] == 3 and now["good"][0] == 8, now                                     # nothing else is touched

got = applypilot("client", "set", "jeanne-martin", "years_total", "13")
assert got.returncode == 0 and "years_total = 13" in got.stdout, (got.stdout, got.stderr)
assert json.loads((folder / "profile.json").read_text(encoding="utf-8")) == {
    "personal": {"full_name": "Jeanne Martin"}, "experience": {"years_of_experience_total": "13"}}
assert applypilot("client", "set", "jeanne-martin", "years_total", "many").returncode == 1

# The same value once more: the excluded postings are judged again, what the AI scored is left alone
conn.execute("UPDATE jobs SET fit_score = 3, score_reasoning = 'crm\nAsks for 10-12 years.' WHERE url = 'marked'")
conn.execute("UPDATE jobs SET full_description = ? WHERE url = 'fifteen'",
             ("With over 25 years of experience in banking, we lead. You bring 8+ years of experience in marketing.",))
conn.commit()
got = applypilot("client", "set", "jeanne-martin", "experience_years", "7-13")
assert "1 postings are no longer excluded, 0 more are to be scored again" in got.stdout, (got.stdout, got.stderr)
assert state()["marked"][0] == 3 and state()["fifteen"][0] is None, state()

# Only what the posting asks for counts, not what the employer says about itself
from applypilot.client import experience_required  # noqa: E402

for text, want in [
    ("With over 30 years of experience in coffee, we lead. Requirements: 10+ years of experience in marketing", (10, None)),
    ("For more than 25 years in Switzerland, our teams have built brands.", None),
    ("Over the past 15 years, the company has grown in Europe.", None),
    ("With over 15 years of experience in coffee, we lead the market", None),
    ("Roche is a pioneer with 15 years of experience in oncology.", None),
    ("Join us: you will benefit from our 30 years of experience in retail", None),
    ("Fort de 25 ans d'expérience, notre groupe est un leader mondial.", None),
    ("You must be at least 18 years old and have a background in sales", None),
    ("Employees receive a sabbatical after 15 years in the company", None),
    ("We are proud of our 20 years of innovation. You bring 8+ years of experience in marketing.", (8, None)),
    ("15+ years of experience in marketing", (15, None)),
    ("- 15+ years growth marketing experience\n- fluent English", (15, None)),
    ("We are looking for a leader with 15+ years of experience in marketing", (15, None)),
    ("Your experience: 15+ years in marketing", (15, None)),
    ("Minimum of 20 years of experience in marketing", (20, None)),
    ("Vous justifiez de 15 ans d’expérience en marketing", (15, None)),
    ("Mindestens 15 Jahre Erfahrung im Marketing", (15, None)),
    ("5+ years of experience in marketing, 2 years in our industry", (5, None)),
    ("between 10 and 15 years of experience", (10, 15)),
    ("entre 10 et 15 ans d'expérience", (10, 15)),
    ("3-5 years of experience in CRM", (3, 5)),
]:
    assert experience_required(text) == want, (text, experience_required(text))

from applypilot.scoring.scorer import build_score_prompt  # noqa: E402

prompt = build_score_prompt()
assert "7-13 years" in prompt and '"15+ years"' in prompt and '"10+ years"' not in prompt and "about 13 year" in prompt, prompt
print("client rules OK")
