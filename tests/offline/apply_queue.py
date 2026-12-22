"""Apply queue: `--url` on a posting never tried, and one role posted twice while a copy is in review."""
import os
import tempfile

os.environ["APPLYPILOT_DIR"] = tempfile.mkdtemp()

import _common  # noqa: E402,F401  (import path)

from applypilot.apply import launcher, prompt  # noqa: E402
from applypilot.apply.duplicates import same_employer, title_key  # noqa: E402
from applypilot.client import build_company_index, client_companies  # noqa: E402
from applypilot.database import get_connection, init_db  # noqa: E402

init_db()
conn = get_connection()
LI = "https://www.linkedin.com/jobs/view/"


def add(url, title, company, fit, rank, location="Basel, BS, Switzerland", resume="/tmp/cv.txt"):
    conn.execute("INSERT INTO jobs (url, title, company, location, site, fit_score, priority_rank, full_description, "
                 "tailored_resume_path) VALUES (?, ?, ?, ?, 'indeed', ?, ?, 'desc', ?)",
                 (url, title, company, location, fit, rank, resume))
    conn.commit()


def status(url):
    return conn.execute("SELECT apply_status FROM jobs WHERE url = ?", (url,)).fetchone()[0]


def next_url():
    job = launcher.acquire_job(min_score=6)
    if job:
        launcher.release_lock(job["url"])
    return job and job["url"]


# ── titles and employers ──
assert title_key("Chef de projet CRM (F/H)") == title_key("Chef de Projet CRM H/F") == "chef de projet crm"
assert title_key("Head of Marketing (m/w/d)") == title_key("Head of Marketing") != title_key("Head of Sales")
idx = build_company_index(client_companies({"company_preset": "global500_euronext100"}))
assert same_employer("Roche", "Roche Diagnostics") and same_employer("F. Hoffmann-La Roche", "Roche", idx)
assert same_employer("AXA / France", "AXA en France", idx) and same_employer("Roche", "Novartis", idx) is False
assert same_employer(None, "Roche") is None

# ── --url on a posting never tried (NULL status) ──
add(LI + "111", "Head of Omnichannel", "Roche", 8, 1)
job = launcher.acquire_job(target_url=LI + "111")
assert job and job["url"] == LI + "111", job
assert launcher.acquire_job(target_url=LI + "111") is None                     # already in progress
assert "right now" in launcher.target_problem(LI + "111")
launcher.release_lock(LI + "111")
assert launcher.acquire_job(target_url=LI + "111?trk=mail")["url"] == LI + "111"   # tracking parameters ignored
launcher.release_lock(LI + "111")
assert launcher.target_problem(LI + "111") is None
assert "not in the database" in launcher.target_problem(LI + "404")
add(LI + "112", "Brand Manager", "Nestlé", 4, None, resume=None)
assert "score 4" in launcher.target_problem(LI + "112")
conn.execute("UPDATE jobs SET score_reasoning = 'EXCLUDED (client rules): country' WHERE url = ?", (LI + "112",))
assert "excluded" in launcher.target_problem(LI + "112")

# ── the same role from a second board waits while the first copy is in review ──
add("https://ch.indeed.com/viewjob?jk=1", "Head of Omnichannel (m/f/d)", "Roche", 8, 2)
add("https://ch.indeed.com/viewjob?jk=2", "Head of Omnichannel", "Novartis", 7, 3)       # other employer
add("https://ch.indeed.com/viewjob?jk=3", "Head of Customer Engagement", "Roche", 7, 4)  # other role
first = launcher.acquire_job(min_score=6)
assert first["url"] == LI + "111"
launcher.mark_review(first["url"])
assert next_url() == "https://ch.indeed.com/viewjob?jk=2"                       # Roche copy skipped, not failed
launcher.mark_result("https://ch.indeed.com/viewjob?jk=2", "failed", "x", permanent=True)
assert next_url() == "https://ch.indeed.com/viewjob?jk=3"                       # a different Roche role is free
launcher.mark_result("https://ch.indeed.com/viewjob?jk=3", "failed", "x", permanent=True)
assert next_url() is None and status("https://ch.indeed.com/viewjob?jk=1") is None

# the agent is told about the copy in review too (employers unknown, or --url)
text = prompt._build_duplicate_check({"url": "new", "title": "Head of Omnichannel", "location": ""})
assert "employer: Roche" in text and "waiting for the candidate to submit" in text

# discarded -> the second copy is available again; applied -> it goes to the agent's duplicate check
launcher.mark_result(LI + "111", "failed", "skipped by user", permanent=True)
assert next_url() == "https://ch.indeed.com/viewjob?jk=1"
launcher.mark_result(LI + "111", "applied")
assert next_url() == "https://ch.indeed.com/viewjob?jk=1"
text = prompt._build_duplicate_check({"url": "https://ch.indeed.com/viewjob?jk=1", "title": "Head of Omnichannel"})
assert "duplicate_application" in text
text = prompt._build_duplicate_check({"url": "x", "title": "Head of Omnichannel (F/H)", "location": "Zürich"})
assert LI + "111" in text                                                       # "(F/H)" does not hide a duplicate

# never apply twice to the same posting by --url
assert launcher.acquire_job(target_url=LI + "111") is None
assert "Already applied" in launcher.target_problem(LI + "111")
launcher.main(target_url=LI + "111")                                            # says why, starts no browser
print("apply queue OK")
