"""Job list for a client who applies himself: only postings whose link was seen working.

Part 1 uses invented page contents; part 2 opens invented pages in a real browser (all requests are
answered locally) and is skipped when no browser is installed."""
import os
import tempfile
from pathlib import Path

root = Path(tempfile.mkdtemp())
folder = root / "ApplyPilot-clients" / "jeanne-martin"
folder.mkdir(parents=True)
os.environ.update(HOME=str(root), APPLYPILOT_DIR=str(folder))

import _common  # noqa: E402,F401  (import path)
import openpyxl  # noqa: E402

from applypilot import client_export as ce  # noqa: E402
from applypilot.database import init_db  # noqa: E402

(folder / "searches.yaml").write_text("""
queries: [{query: Head of Marketing, tier: 1}]
client:
  company_preset: global500_euronext100
  companies_only: true
  priority: [country, company, salary, fit]
  countries: [Switzerland, Ireland, Canada]
  search_by: keywords
""", encoding="utf-8")
conn = init_db()
LI = "https://www.linkedin.com/jobs/view/"
LONG = "Lead the global marketing team across regions. " * 40
T = "Head of Omnichannel"


def add(url, title, company, location, fit=8, app=None, desc=LONG, status=None):
    conn.execute("INSERT INTO jobs (url, title, company, location, site, fit_score, score_reasoning, full_description, "
                 "application_url, apply_status) VALUES (?, ?, ?, ?, 'x', ?, 'CRM, Omnichannel\nGood match', ?, ?, ?)",
                 (url, title, company, location, fit, desc, app, status))
    conn.commit()


# ── judging a page ──
def page(text="", heads="", apply=True, status=200, url="https://careers.x.test/1", **kw):
    return {"url": url, "status": status, "text": text, "heads": heads, "apply": apply, "offsite": "", **kw}


J = lambda info, title=T: ce.judge(info, title)[0]  # noqa: E731
assert J(page(f"Careers {T} (m/f/d) Basel")) == "live"
assert J(page(f"{T} Basel", apply=False)) == "unsure"
assert J(page("All our jobs: Accountant, Nurse")) == "unsure"                       # sent to the general careers page
assert J(page(f"{T} No longer accepting applications")) == "closed"
assert J(page("Cette offre n'est plus disponible")) == "closed"
assert J(page("The page you are looking for doesn\u2019t exist.")) == "closed"      # Workday, typographic apostrophe
assert J(page(status=404)) == "closed" and J(page(status=403)) == "unsure" and J(page(status=429)) == "unsure"
assert J(page(T, url="https://www.linkedin.com/authwall?x=1")) == "unsure"
assert J(page("x", heads="Global Head Digital Marketing Operations, Basel"), "Head of Digital Marketing Operations") == "live"

# ── links ──
assert ce.board_name("https://ch.linkedin.com/jobs/view/1") == "LinkedIn" and ce.board_name("https://ie.indeed.com/x") == "Indeed"
assert ce.board_name("https://roche.wd3.myworkdayjobs.com/x") is None
assert ce.clean_link("https://ch.linkedin.com/jobs/view/head-of-x-at-roche-4491782279?trk=a") == LI + "4491782279"
assert ce.clean_link("https://x.test/#/job/12?utm_source=li") == "https://x.test/#/job/12?utm_source=li"
assert ce.clean_link("https://x.test/job?ref=R59&utm_source=li") == "https://x.test/job?ref=R59"
code = '<!--"https://www.linkedin.com/jobs/view/externalApply/1?url=https%3A%2F%2Fcareers%2Eroche%2Ecom%2Fjob%2F7%3Fa%3D1&urlHash=x"-->'
assert ce.offsite_url(code) == "https://careers.roche.com/job/7?a=1"

# ── the list ──
SIGNUP = "https://www.linkedin.com/signup/cold-join?source=jobs"
add(LI + "4491700001", T, "Roche", "Basel, BS, Switzerland", app=SIGNUP)                         # official link via LinkedIn
add("https://ch.indeed.com/viewjob?jk=1", T + " (m/f/d)", "Roche", "Basel, Basel, Switzerland")  # the same role
add(LI + "4491700002", "VP Marketing", "Aer Lingus", "Dublin, Ireland")                          # LinkedIn only, works
add(LI + "4491700003", "Brand Director", "Nestlé", "Vevey, VD", app="https://jobs.nestle.test/3")     # closed at the employer
add(LI + "4491700004", "Growth Director", "Novartis", "Basel, BS", app="https://jobs.novartis.test/4")  # cannot be confirmed
add(LI + "4491700005", "CRM Director", "Glencore", "Baar, ZG", desc="Short teaser.")             # full text says: not a match
add(LI + "4491700006", "Media Director", "UBS", "Zürich, ZH", fit=4)                             # below the score
add(LI + "4491700007", "Sales Director", "UBS", "Zürich, ZH", status="applied")
PAGES = {
    LI + "4491700001": page(T, offsite=code, url=LI + "4491700001"),
    "https://careers.roche.com/job/7?a=1": page(T, url="https://careers.roche.com/job/7?a=1&utm_source=linkedin"),
    LI + "4491700002": page("VP Marketing at Aer Lingus", url="https://ie.linkedin.com/jobs/view/vp-marketing-4491700002"),
    "https://jobs.nestle.test/3": page("This position has been filled"),
    LI + "4491700003": page("Brand Director", url=LI + "4491700003"),
    LI + "4491700005": page("CRM Director " + "Oil trading desk. " * 100, url=LI + "4491700005"),
}
opened = []


def fake_open(url, title):
    opened.append(url)
    return PAGES.get(url, page(status=403, url=url))


def no_site(company, title, location):
    return {"status": "unknown"}                     # employers' career sites: see careers_sites.py


def fake_scorer():
    rows = conn.execute("SELECT url, full_description FROM jobs WHERE fit_score IS NULL").fetchall()
    assert [r[0] for r in rows] == [LI + "4491700005"] and "Oil trading desk" in rows[0][1]
    conn.execute("UPDATE jobs SET fit_score = 3, score_reasoning = 'no' WHERE fit_score IS NULL")
    conn.commit()


out = ce.export(6, conn=conn, open_page=fake_open, scorer=fake_scorer, careers=no_site)
assert [(i["company"], i["link"], i["source"]) for i in out["ready"]] == [
    ("Roche", "https://careers.roche.com/job/7?a=1", "公司官网"),
    ("Aer Lingus", LI + "4491700002", "LinkedIn")], out["ready"]
assert len(out["ready"][0]["urls"]) == 2                                             # Indeed and LinkedIn copies are one line
assert SIGNUP not in opened
assert [i["company"] for i in out["closed"]] == ["Nestlé"] and [i["company"] for i in out["dropped"]] == ["Glencore"]
assert [i["company"] for i in out["check"]] == ["Novartis"] and "403" in out["check"][0]["note"], out["check"]
ws = openpyxl.load_workbook(out["file"]).active
rows = list(ws.iter_rows(values_only=True))
assert len(rows) == 3 and rows[1][:4] == ("Switzerland", "Roche", 176, T) and rows[1][-1] == "是", rows
assert ws["H2"].hyperlink.target == "https://careers.roche.com/job/7?a=1"
assert "Novartis" in str(list(openpyxl.load_workbook(out["check_file"]).active.values))

# second run: nothing is opened again except what could not be confirmed; the operator confirms it by hand
opened.clear()
assert ce.set_link("https://ch.linkedin.com/jobs/view/growth-director-at-novartis-4491700004", "https://www.novartis.test/job/4", conn=conn) == 1
out = ce.export(6, conn=conn, open_page=fake_open, scorer=fake_scorer, careers=no_site)
assert opened == [] and [i["company"] for i in out["ready"]] == ["Roche", "Novartis", "Aer Lingus"], (opened, out["ready"])
assert out["dropped"] == []
assert {i["company"]: i["new"] for i in out["ready"]} == {"Roche": False, "Novartis": True, "Aer Lingus": False}
assert [i["link"] for i in out["ready"] if i["company"] == "Novartis"] == ["https://www.novartis.test/job/4"]

# ── countries: Japan is out, an unknown country is for the operator to look at ──
add("https://careers.astrazeneca.test/1", "\u3010Alexion Japan\u3011Omnichannel Lead", "AstraZeneca", "Tamachi")
add("https://careers.astrazeneca.test/2", "Omnichannel Director", "AstraZeneca", "Building 7")
add("https://careers.astrazeneca.test/3", "CRM Director", "AstraZeneca", "Building 7, Osaka")
out = ce.export(conn=conn, open_page=lambda url, title: page(f"{title} Apply", url=url), scorer=lambda: None, careers=no_site)
assert "AstraZeneca" not in [i["company"] for i in out["ready"]], out["ready"]
assert [(i["title"], i["note"]) for i in out["check"]] == [("Omnichannel Director", "链接有效，但看不出在哪个国家，请看一眼")], out["check"]
from applypilot.client import detect_country as where  # noqa: E402
assert [where(x) for x in ("Japan - Tokyo", "Korea, Republic of", "Lima, Peru", "Hong Kong SAR", "Atlanta, Georgia")] == \
    ["Japan", "South Korea", "Peru", "Hong Kong", "Georgia"]
assert [where(x) for x in ("Rotkreuz", "Aalst", "Paris", "Dublin 2", "Building 7", "London, UK")] == \
    ["Switzerland", "Belgium", "France", "Ireland", None, "United Kingdom"]
assert ce.export(6, new_only=True, conn=conn, open_page=fake_open, careers=no_site)["ready"] == []
assert ce.set_link(LI + "4491700002", closed=True, conn=conn) == 1
assert "Aer Lingus" not in [i["company"] for i in ce.export(6, conn=conn, open_page=fake_open, careers=no_site)["ready"]]
print("job list OK")

# ── part 2: a real browser ──
try:
    checker = ce.LinkChecker().__enter__()
except Exception as e:
    print("no browser here, part 2 skipped:", str(e).splitlines()[0])
    raise SystemExit(0)
ce.DEFAULT_PAUSE, ce.HOST_PAUSE = 0, {}
HTML = {
    "/late": f"<title>Careers</title><div id=a></div><script>setTimeout(()=>{{a.innerHTML='<h1>{T}</h1><button>Apply now</button>'}},1500)</script>",
    "/frame": "<title>iCIMS</title><iframe src='/inner'></iframe>",
    "/inner": f"<h1>{T} (M/W/D)</h1><a href='/go'>Jetzt bewerben</a>",
    "/moved": "<title>Careers</title><h1>Join us</h1><p>Search all jobs</p><button>Apply filters</button>",
    "/gone": "<h1>Oops</h1><p>The job you are looking for is no longer open.</p>",
    "/jobs/view/4491700001": f"<title>Roche hiring {T}</title><h1>{T}</h1><button>Apply</button>"
                             f"<div class='show-more-less-html__markup'>{LONG}</div><code id='applyUrl' style='display:none'>{code}</code>",
}


def answer(route):
    path = "/" + route.request.url.split("://", 1)[1].split("/", 1)[1].split("?")[0]
    body = HTML.get(path)
    route.fulfill(status=200 if body else 404, content_type="text/html; charset=utf-8", body=body or "<h1>Not found</h1>")


checker._page.route("**/*", answer)
got = {p: ce.judge(checker.open("https://careers.x.test" + p, T), T)[0] for p in ("/late", "/frame", "/gone", "/none")}
assert got == {"/late": "live", "/frame": "live", "/gone": "closed", "/none": "closed"}, got
short = ce.read_page(checker._page, "https://careers.x.test/moved", T, timeout=1)
assert ce.judge(short, T)[0] == "unsure"
li = checker.open(LI + "4491700001", T)
assert ce.judge(li, T)[0] == "live" and ce.offsite_url(li["offsite"]) == "https://careers.roche.com/job/7?a=1", li
assert len(li["desc"]) > 1000 and "Apply" not in li["desc"]                          # the posting text, nothing around it
checker.__exit__(None, None, None)
print("browser check OK")
