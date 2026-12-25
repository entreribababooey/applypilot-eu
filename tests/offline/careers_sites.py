"""Employers' own career sites: finding one role when the job boards refuse, and searching them directly.
The Workday answers are invented; nothing is sent."""
import io
import json
import os
import tempfile
import urllib.error
from pathlib import Path

root = Path(tempfile.mkdtemp())
folder = root / "ApplyPilot-clients" / "jeanne-martin"
folder.mkdir(parents=True)
os.environ.update(HOME=str(root), APPLYPILOT_DIR=str(folder))

import _common  # noqa: E402,F401  (import path)

from applypilot import client_export as ce  # noqa: E402
from applypilot.client import build_company_index, client_companies, client_settings  # noqa: E402
from applypilot.database import init_db  # noqa: E402
from applypilot.discovery import careers, pace, workday  # noqa: E402

(folder / "searches.yaml").write_text("""
queries:
  - {query: Global Marketing Director, tier: 1}
  - {query: Head of Growth, tier: 1}
  - {query: Directeur Marketing, tier: 1, markets: [france]}
client:
  company_preset: global500_euronext100
  companies_only: true
  salary_min: 95000
  countries: [Switzerland, United Kingdom]
  search_by: keywords
""", encoding="utf-8")
conn = init_db()


class Clock:
    """No real waiting: sleeping moves the clock."""
    now = 1_000_000.0
    time = staticmethod(lambda: Clock.now)

    @staticmethod
    def sleep(s):
        Clock.now += s


pace.time = Clock

# ── addresses ──
pw = careers.parse_workday
assert pw("https://roche.wd3.myworkdayjobs.com/en-US/roche-ext/job/Basel/Head_2025-1") == \
    {"base_url": "https://roche.wd3.myworkdayjobs.com", "tenant": "roche", "site_id": "roche-ext"}
assert pw("https://x.wd1.myworkdayjobs.com/Careers/job/Paris/T_1")["site_id"] == "Careers"
assert pw("https://wd3.myworkdaysite.com/en-US/recruiting/acme/External/job/x")["tenant"] == "acme"
assert pw("https://careers.roche.com/x") is None and pw(None) is None
assert careers.search_page("https://careers.x.test/global/en/job/123/Head") == "https://careers.x.test/global/en/search-results?keywords={q}"
assert careers.search_page("https://jobs.x.test/job/Basel-Head-of-X/987654/") == "https://jobs.x.test/search/?q={q}"
terms = careers.title_terms(["Global Marketing Director", "Head of Growth", "Director Demand Generation"], ["PR"])
assert {"marketing", "growth", "demand generation", "omnichannel", "pr"} <= terms and not {"director", "demand"} & terms
for t in ("Head of Customer Engagement Products, Pharma", "Head of Omnichannel Product Suite", "Head of CRM", "VP, Marketing",
          "Head of Customer Communications & Retention", "Demand Generation Lead", "PR Director"):
    assert careers.in_field(t, terms), t
for t in ("Power Generation Engineer", "Demand Planning Manager", "Customer Service Agent", "Head of Finance"):
    assert not careers.in_field(t, terms), t
assert careers.title_terms(["Head of Finance"]) == {"finance"}                        # no marketing words for other fields

# ── an invented Workday ──
LONG = "<p>" + "Lead the marketing team in Europe. " * 40 + "</p>"
POSTINGS = {
    "/job/Basel/Head-of-Growth_1": dict(title="Head of Growth", location="Basel", country="Switzerland"),
    "/job/Basel/Head-of-Growth_2": dict(title="Head of Growth", location="Building 7", country="Ruritania"),
    "/job/Basel/Brand-Marketing-Director_3": dict(title="Brand Marketing Director", location="Kaiseraugst",
                                                  additionalLocations=["London"], country="Switzerland"),
    "/job/Basel/Marketing-Intern_4": dict(title="Marketing Intern", location="Basel", country="Switzerland"),
    "/job/Basel/Chemist_5": dict(title="Chemist", location="Basel", country="Switzerland"),
    "/job/Basel/Old-Marketing_6": dict(title="Old Marketing Role", location="Basel", country="Switzerland", canApply=False),
}
FACETS = [{"facetParameter": "locationMainGroup", "values": [
    {"facetParameter": "locationCountry", "descriptor": "Country", "values": [
        {"descriptor": "Switzerland", "id": "ch1"}, {"descriptor": "Korea, Republic of", "id": "kr1"}]}]}]
requests = []


def fake_urlopen(req, timeout=30):
    requests.append((req.full_url, json.loads(req.data) if req.data else None))
    if "roche.wd3" not in req.full_url:
        raise urllib.error.HTTPError(req.full_url, 422 if "barclays" in req.full_url else 503, "no", {}, None)
    if req.data:
        body = json.loads(req.data)
        only = body["appliedFacets"].get("locationCountry")
        hits = [(p, d) for p, d in POSTINGS.items() if not only or d["country"] == "Switzerland"]
        return io.BytesIO(json.dumps({"total": len(hits), "facets": FACETS, "jobPostings": [
            {"title": d["title"], "externalPath": p, "locationsText": d["location"]} for p, d in hits]}).encode())
    d = dict(POSTINGS[req.full_url.split("roche-ext")[1]])
    d["country"] = {"descriptor": d["country"]}
    return io.BytesIO(json.dumps({"jobPostingInfo": {**d, "jobDescription": LONG}}).encode())


workday._urlopen = fake_urlopen
BASE = "https://roche.wd3.myworkdayjobs.com/roche-ext"
index = build_company_index(client_companies(client_settings()))


def add(url, title, company, location, app=None, fit=8):
    conn.execute("INSERT INTO jobs (url, title, company, location, site, fit_score, score_reasoning, full_description, "
                 "application_url) VALUES (?, ?, ?, ?, 'x', ?, 'Growth', ?, ?)",
                 (url, title, company, location, fit, "text " * 400, app))
    conn.commit()


# ── one role ──
sites = careers.Sites(conn, index, seeds=None)
assert careers.find_role(sites, "Roche", "Head of Growth", "Basel, BS, Switzerland")["status"] == "unknown"   # no site known
add("https://x.test/old", "Something", "Roche", "Basel, BS", app=BASE + "/job/Basel/Something_0", fit=2)
sites = careers.Sites(conn, index, seeds=None)                                       # learnt from a posting's link
assert [s["site_id"] for ss in sites.workday.values() for s in ss] == ["roche-ext"]
got = careers.find_role(sites, "F. Hoffmann-La Roche", "Head of Growth (m/f/d)", "Basel, Basel, Switzerland")
assert got["status"] == "live" and got["link"] == BASE + "/job/Basel/Head-of-Growth_1" and len(got["text"]) > 1000, got
assert careers.find_role(sites, "Roche", "Head of Growth", "Zürich, ZH, Switzerland")["status"] == "absent"   # other city
assert careers.find_role(sites, "Roche", "Head of Growth", "Switzerland")["status"] == "live"                 # country only
assert careers.find_role(sites, "Roche", "Old Marketing Role", "Basel")["status"] == "absent"                 # cannot apply any more
assert careers.find_role(sites, "Unlisted AG", "Head of Growth", "Basel")["status"] == "unknown"

# ── the client's list when LinkedIn and Indeed refuse ──
LI = "https://www.linkedin.com/jobs/view/"
add(LI + "4491700001", "Head of Growth", "Roche", "Basel, BS, Switzerland")
add(LI + "4491700002", "Head of Loyalty", "Roche", "Basel, BS, Switzerland")
opened = []


def refused(url, title):
    opened.append(url)
    return {"url": url, "status": 429, "text": "", "heads": "", "apply": False, "offsite": ""}


out = ce.export(6, conn=conn, open_page=refused)
assert [(i["title"], i["link"], i["source"]) for i in out["ready"]] == [
    ("Head of Growth", BASE + "/job/Basel/Head-of-Growth_1", "公司官网")], out["ready"]
assert LI + "4491700001" not in opened                                               # found without asking LinkedIn
assert len(out["check"]) == 1 and "官网搜不到" in out["check"][0]["note"] and "429" in out["check"][0]["note"]

# ── a link that now opens a list of openings: follow the role, or say that it is a list ──
listing = {"url": "https://jobs.x.test/list", "status": 200, "text": "Openings: Head of Growth, Nurse", "heads": "Openings",
           "h1": "Openings", "apply": True, "offsite": "", "links": [("Head of Growth\nBasel", "https://jobs.x.test/job/9")]}
assert ce.judge(listing, "Head of Growth") == ("unsure", "打开的是职位列表，不是这个职位的页面")
post = dict(listing, url="https://jobs.x.test/job/9", h1="Head of Growth", heads="Head of Growth", links=[])
res = ce.check_role([{"title": "Head of Growth", "company": "UBS", "location": "Basel", "url": LI + "1", "application_url":
                      "https://jobs.x.test/old"}], lambda u, t: post if u.endswith("/9") else listing)
assert res["status"] == "live" and res["link"] == "https://jobs.x.test/job/9", res

# ── searching the sites directly ──
conn.execute("DELETE FROM jobs WHERE url LIKE '%linkedin%'")
conn.commit()
requests.clear()
stats = careers.run_careers_discovery(conn=conn)
rows = {r["title"]: dict(r) for r in conn.execute("SELECT * FROM jobs WHERE strategy = 'workday_api'")}
assert set(rows) == {"Head of Growth", "Brand Marketing Director"}, rows.keys()       # no intern, no chemist, no Korea
r = rows["Brand Marketing Director"]
assert r["location"] == "Kaiseraugst, Switzerland" and r["country"] == "Switzerland" and r["detail_scraped_at"], r
assert r["application_url"] == BASE + "/job/Basel/Brand-Marketing-Director_3" and r["fit_score"] is None
texts = [b["searchText"] for u, b in requests if b and "roche.wd3" in u]
assert texts == ["marketing"], texts                      # few searches: one that was read to its end is enough
filters = [b["appliedFacets"] for u, b in requests if b and "roche.wd3" in u]
assert filters == [{}], filters                          # one answer held everything: no second request
state = json.loads((folder / "careers_sites.json").read_text(encoding="utf-8"))
assert state["https://barclays.wd3.myworkdayjobs.com/external_career_site_barclays"]["ok"] is False      # wrong address: left out
assert state["https://roche.wd3.myworkdayjobs.com/roche-ext"]["ok"] is True
assert not any("astrazeneca" in k for k in state)                                     # did not answer: tried again next time
requests.clear()
assert careers.run_careers_discovery(conn=conn)["new"] == 0
assert not any("barclays" in u or "roche.wd3" in u for u, _ in requests)            # wrong address; searched a moment ago
assert any("astrazeneca" in u for u, _ in requests)                                 # did not answer before: asked again
assert careers.short_queries(["VP Marketing", "Global Marketing Director", "Head of Digital Marketing", "Head of Growth",
                              "Director Account Based Marketing"])[:-1] == ["VP Marketing", "Head of Digital Marketing", "Head of Growth"]
assert careers.site_searches(["Head of Finance", "Head of Treasury"]) == ["Head of Finance", "Head of Treasury"]
assert careers.site_searches(["VP Marketing", "Head of Growth", "Head of Pricing"]) == ["marketing", "omnichannel", "Head of Pricing"]

# ── a big employer: filtered by country, page after page while titles fit ──
asked = []


def big_urlopen(req, timeout=30):
    if not req.data:
        n = int(req.full_url.rsplit("_", 1)[1])
        return io.BytesIO(json.dumps({"jobPostingInfo": {"title": f"Marketing Director {n}", "location": "Basel", "country":
                                      {"descriptor": "Switzerland"}, "jobDescription": LONG}}).encode())
    b = json.loads(req.data)
    asked.append((b["searchText"], b["offset"], bool(b["appliedFacets"])))
    n, wide = b["offset"], b["searchText"] == "marketing"
    title = "Marketing Director" if n < 40 else "Nurse"
    posts = [{"title": f"{title} {k}", "externalPath": f"/job/Basel/M_{k}", "locationsText": "Basel"} for k in range(n, n + 20)]
    return io.BytesIO(json.dumps({"total": (900 if wide else 0) if n == 0 else 0, "facets": FACETS,
                                  "jobPostings": posts if wide else []}).encode())


workday._urlopen = big_urlopen
big = careers.Sites(conn, index, seeds=None)
site = {"base_url": "https://big.wd3.myworkdayjobs.com", "tenant": "big", "site_id": "Careers", "name": "UBS"}
jobs, complete = careers.search_employer(big, site, ["marketing", "omnichannel"], {"marketing"}, client_settings(), set())
assert complete and len(jobs) == 40, len(jobs)
assert asked == [("marketing", 0, False), ("marketing", 0, True), ("marketing", 20, True), ("marketing", 40, True),
                 ("omnichannel", 0, True)], asked

# ── "too many requests" ──
ROLE = {"title": "Head of Marketing", "externalPath": "/job/Zurich/Head-of-Marketing_9", "locationsText": "Zurich"}
hits, always, busy_until = [], set(), {"n": 0}


def limited_urlopen(req, timeout=30):
    host = req.full_url.split("/")[2].split(".")[0]
    hits.append((Clock.now, host))
    if host in always or "*" in always or busy_until["n"] > 0:
        busy_until["n"] -= 1
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
    if req.data:
        first = json.loads(req.data)["offset"] == 0
        return io.BytesIO(json.dumps({"total": 45 if first else 0, "jobPostings": [
            ROLE if first else dict(ROLE, title="Chemist", externalPath="/job/Zurich/Chemist_8")]}).encode())
    return io.BytesIO(json.dumps({"jobPostingInfo": {"title": ROLE["title"], "location": "Zurich", "country": {"descriptor":
                                  "Switzerland"}, "jobDescription": LONG}}).encode())


def run(**refusing):
    hits.clear()
    careers.PACES.clear()
    always.clear()
    always.update(refusing.get("hosts", ()))
    busy_until["n"] = refusing.get("first", 0)
    return careers.run_careers_discovery(conn=conn)


workday._urlopen = limited_urlopen
seeds = folder / "seeds.csv"
names = ["UBS", "Nestlé", "Novartis", "Barclays", "HSBC", "AstraZeneca"]
seeds.write_text("company,url\n" + "".join(f"{n},https://s{i}.wd3.myworkdayjobs.com/Careers\n" for i, n in enumerate(names)),
                 encoding="utf-8")
real_sites = careers.Sites
careers.Sites = lambda c, i: real_sites(c, i, seeds=seeds, others=None)
conn.execute("DELETE FROM jobs")
conn.commit()
state_file = folder / "careers_sites.json"
shared_file = folder.parent / "workday_centres.json"


def forget():
    state_file.unlink()
    shared_file.unlink(missing_ok=True)


forget()
got = run(first=1)                                                                  # refused once: waits, loses nothing
assert (got["new"], got["left"]) == (6, 0), got
assert hits[1][0] - hits[0][0] >= 60 and hits[1][1] == hits[0][1]
assert min(b[0] - a[0] for a, b in zip(hits, hits[1:])) >= 10 - 1e-6                 # never two at once
assert run()["new"] == 0 and not hits                                               # a second run repeats nothing
one = careers.Sites(conn, index)
careers.pace_for(one, {"base_url": "https://s1.wd3.myworkdayjobs.com"}).gap = 33.0
one.save()
careers.PACES.clear()
assert careers.pace_for(one, {"base_url": "https://s1.wd3.myworkdayjobs.com"}).gap == 33.0   # the next run starts at the last speed
assert careers.pace_for(one, {"base_url": "https://s1.wd5.myworkdayjobs.com"}).gap == 10.0   # each data centre has its own
forget()

got = run(hosts=["s0"])                                                             # one site always refuses: the others are searched
assert got["left"] == 1 and {h for _, h in hits} == {f"s{i}" for i in range(6)}, got
assert hits[-1][1] == "s0"                                                          # and it is asked again at the end
assert run()["left"] == 0 and {h for _, h in hits} == {"s0"}                        # the next run asks only that one

forget()
got = run(hosts=["*"])                                                              # everything refuses: stop early
assert got["left"] == 6 and len(hits) == 6, (got, len(hits))
assert run()["left"] == 6 and not hits                                              # and leave them alone for some hours
kept = state_file.read_text(encoding="utf-8")
state_file.unlink()                                                                 # another data folder, the same connection
assert run()["left"] == 6 and not hits
state_file.write_text(kept, encoding="utf-8")
index = build_company_index(client_companies(client_settings()))
one = careers.Sites(conn, index)
hits.clear()
assert careers.find_role(one, "UBS", "Head of Marketing", "Zurich")["status"] == "unknown" and not hits    # boards are asked instead

# one data centre refuses everything: the other one is searched to its end
forget()
conn.execute("DELETE FROM jobs")
conn.commit()
seeds.write_text("company,url\n" + "".join(f"{n},https://s{i}.wd{3 if i < 3 else 5}.myworkdayjobs.com/Careers\n"
                                           for i, n in enumerate(names)), encoding="utf-8")
got = run(hosts=["s3", "s4", "s5"])
assert (got["new"], got["left"]) == (3, 3) and "s5" not in {h for _, h in hits}, got
hits.clear()
assert run()["left"] == 3 and not hits

# a data centre that lets a request through now and then must not hold up the run
import threading  # noqa: E402

forget()
conn.execute("DELETE FROM jobs")
conn.commit()
stuck = threading.Event()


def crawling(req, timeout=30):
    if ".wd5." in req.full_url:
        stuck.wait(20)
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
    return limited_urlopen(req, timeout)


always.clear()
careers.PACES.clear()
careers.PATIENCE_MINUTES = 0.02
workday._urlopen = crawling
got = careers.run_careers_discovery(conn=conn)
assert (got["new"], got["left"]) == (3, 3) and careers.PACES["wd5"].closed, got
saved = json.loads(state_file.read_text(encoding="utf-8"))
assert list(saved["_rest"]) == ["wd5"], saved["_rest"]
stuck.set()

# a refusal is no progress: employers that answer once and then refuse do not start the clock again
import time as real_time  # noqa: E402

forget()
conn.execute("DELETE FROM jobs")
conn.commit()
asked: dict[str, int] = {}


def half_open(req, timeout=30):
    host = req.full_url.split("/")[2].split(".")[0]
    if ".wd5." in req.full_url:
        asked[host] = asked.get(host, 0) + 1
        real_time.sleep(0.3)
        if asked[host] % 4 != 1:                       # one answer, then three refusals: the employer is given up
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
    return limited_urlopen(req, timeout)


for patience, refused in ((0.03, 5), (5, 0.03)):       # nobody done for so long; refused, and searched for so long
    asked.clear()
    careers.PACES.clear()
    careers.PATIENCE_MINUTES, careers.REFUSED_MINUTES = patience, refused
    workday._urlopen = half_open
    begun = real_time.monotonic()
    got = careers.run_careers_discovery(conn=conn)
    assert got["left"] == 3 and careers.PACES["wd5"].closed and real_time.monotonic() - begun < 4, (got, asked)
    assert list(json.loads(state_file.read_text(encoding="utf-8"))["_rest"]) == ["wd5"]
    forget()
careers.PATIENCE_MINUTES, careers.REFUSED_MINUTES = 10, 20

# an address that finds nothing at all is left out, and said so
workday._urlopen = lambda req, timeout=30: io.BytesIO(b'{"total": 0, "jobPostings": []}')
careers.PACES.clear()
gone = {"base_url": "https://bayer.wd103.myworkdayjobs.com", "tenant": "bayer", "site_id": "Old", "name": "Bayer"}
assert careers.centre(gone) == "wd103"
assert careers.search_employer(one, gone, ["marketing", "omnichannel"], {"marketing"}, client_settings(), set()) == ([], False)
assert not one.usable(gone)
print("career sites OK")
