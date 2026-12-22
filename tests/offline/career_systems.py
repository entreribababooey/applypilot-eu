"""Career sites on Phenom, SuccessFactors and Eightfold: addresses, search, full text, robots.txt.
All answers are invented; nothing is sent."""
import io
import json
import os
import tempfile
import urllib.error
from pathlib import Path
from urllib.parse import parse_qs, urlparse

root = Path(tempfile.mkdtemp())
folder = root / "ApplyPilot-clients" / "jeanne-martin"
folder.mkdir(parents=True)
os.environ.update(HOME=str(root), APPLYPILOT_DIR=str(folder))

import _common  # noqa: E402,F401  (import path)

from applypilot.client import build_company_index, client_companies, client_settings  # noqa: E402
from applypilot.database import init_db  # noqa: E402
from applypilot.discovery import career_systems as systems  # noqa: E402
from applypilot.discovery import careers, pace, workday  # noqa: E402

(folder / "searches.yaml").write_text("""
queries:
  - {query: Global Marketing Director, tier: 1}
client:
  company_preset: global500_euronext100
  companies_only: true
  salary_min: 95000
  countries: [Switzerland, United Kingdom, Canada]
  search_by: keywords
""", encoding="utf-8")
conn = init_db()


class Clock:
    now = 1_000_000.0
    time = staticmethod(lambda: Clock.now)

    @staticmethod
    def sleep(s):
        Clock.now += s


pace.time = Clock

# ── addresses ──
at = systems.parse_site
assert at("https://careers.x.test/global/en/job/123/Head-of-Y") == \
    {"kind": "phenom", "base_url": "https://careers.x.test", "site_id": "global/en"}
assert at("https://jobs.x.test/Mexico/job/Mexico-City-Head-of-Y/1163155201/")["kind"] == "successfactors"
assert at("https://jobs.x.test/careers/job/562949975079670-head?domain=x.test") == \
    {"kind": "eightfold", "base_url": "https://jobs.x.test", "site_id": "careers", "domain": "x.test"}
assert at("https://jobs.x.test/careers?pid=563018698045566&sort_by=timestamp")["kind"] == "eightfold"
assert at("https://ab12.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/fr/sites/CX_1/job/42/?x=1") == \
    {"kind": "oracle", "base_url": "https://ab12.fa.us2.oraclecloud.com", "site_id": "CX_1"}
for other in ("https://career4.successfactors.com/career?x=1", "https://x.test/en/job/new-york/manager/3456/47800059136", None,
              "https://roche.wd3.myworkdayjobs.com/roche-ext/job/Basel/Head_2025-1", "https://x.test/careers"):
    assert at(other) is None, other
assert systems._sf_place("Vevey, VD, CH, 1800") == "Vevey, VD, Switzerland" and systems._sf_place("Gurgaon, IN") == "Gurgaon, IN"
assert systems.country_of("Paris, Texas, United States") not in ("France", None) and systems.country_of("Whippany,New Jersey,Canada") == "Canada"

# robots.txt: the longest rule counts, whatever the order
rules, delay = systems.robots_rules("User-agent: Bad\nDisallow: /\n\nUser-agent: *\nDisallow: /\nAllow: /careers\nAllow: /api/pcsx\n"
                                    "Disallow: /*.pdf$\nCrawl-delay: 5 # s\n\nUser-agent: Other\nAllow: /")
assert delay == 5 and [systems.robots_allow(rules, p) for p in ("/api/pcsx/search?q=1", "/careers", "/api/x", "/careers/a.pdf", "/")] == \
    [True, True, False, True, False]
assert systems.robots_allow([], "/x") and not systems.robots_allow([(False, "/search/")], "/search/?q=x")

# ── invented sites ──
LONG = "<p>" + "Lead the marketing team in Europe. " * 40 + "</p>"
calls = []
robots = {}


def bad(url, code, body=b"no"):
    return urllib.error.HTTPError(url, code, "no", {}, io.BytesIO(body))


def phenom(url, body):
    if body["ddoKey"] == "jobDetail":
        return {"jobDetail": {"data": {"job": {"title": "x", "description": LONG}}}}
    everywhere = [("P1", "Head of Omnichannel", "Basel", "Switzerland"), ("P2", "Marketing Director", "Texas", "United States"),
                  ("P3", "Marketing Intern", "Bern", "Switzerland"), ("P4", "Nurse", "Bern", "Switzerland")]
    picked = body["selected_fields"].get("country")
    jobs = [{"jobId": i, "jobSeqNo": f"XX{i}GLOBAL", "title": t, "city": c, "country": n, "multi_location": [f"{c}, {n}"],
             "applyUrl": f"https://x.wd3.myworkdayjobs.com/Ext/job/{c}/{i}/apply"}
            for i, t, c, n in everywhere if not picked or n in picked]
    return {"refineSearch": {"totalHits": 400 if not picked else len(jobs), "data": {"jobs": jobs, "aggregations": [
        {"field": "country", "value": {"Switzerland": 3, "United States": 397}}]}}}


def sf_page(rows, total):
    line = '<tr class="data-row"><td><a class="jobTitle-link" href="/job/{p}/{i}/">{t}</a><span class="jobLocation">{w}</span></td></tr>'
    twice = [line.format(p=t.replace(" ", "-"), i=i, t=t, w=w) for i, t, w in rows for _ in range(2)]
    return f'<form action="/search/"></form><span class="paginationLabel">Results <b>1 – {len(rows)}</b> of <b>{total}</b></span>' \
           f'<table>{"".join(twice)}</table>'


def successfactors(url, filtered=True):
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    if "/job/" in url:
        return f'<h1><span itemprop="title">x</span></h1><span itemprop="description"><span class="jobdescription">{LONG}</span></span>'
    rows = {"CH": [("1200000001", "Head of Connected Consumer Experience", "Vevey, VD, CH, 1800")],
            "GB": [("1200000002", "Brand Director", "Gatwick, GB, RH10 9AD")], "CA": []}
    if not filtered:
        mixed = [("1200000001", "Marketing Director", "Vevey, CH")] + [(f"13000000{n:02}", "Marketing Lead", "Pune, IN") for n in range(9)]
        return sf_page(mixed if not q.get("startrow") else [], 10)
    return sf_page(rows[q["optionsFacetsDD_country"]], len(rows[q["optionsFacetsDD_country"]]))


def eightfold(url):
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert q["domain"] in ("bayer.com", "vodafone.com"), url
    if "position_details" in url:
        return {"data": {"jobDescription": LONG}}
    if "/api/apply/v2/jobs/" in url:
        return {"job_description": LONG}
    rows = [{"id": 562949975079670, "name": "Marketing Director Europe", "locations": ["Zurich,Zurich,Switzerland", "Milan,Italy"],
             "positionUrl": "/careers/job/562949975079670"},
            {"id": 562949975079671, "name": "Marketing Director", "locations": ["Paris,Texas,United States"],
             "positionUrl": "/careers/job/562949975079671"}] if q.get("location") in (None, "Switzerland") else []
    return {"data": {"positions": rows, "count": len(rows)}} if "pcsx" in url else {"positions": rows, "count": len(rows)}


def oracle(url):
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert q["expand"] and "siteNumber=CX_9" in q["finder"], url
    if "Details" in url:
        return {"items": [{"Id": "71", "ExternalDescriptionStr": LONG, "ExternalQualificationsStr": "<p>MBA</p>"}]}
    assert 'keyword="' in q["finder"], url
    rows = [("71", "Marketing Director", "DUBLIN, Ireland", "IE", [("Geneva, Switzerland", "CH")]),
            ("72", "Brand Marketing Lead", "Paris, TX, United States", "US", []), ("73", "Head of Growth Marketing", "Geneva", "CH", [])]
    if "selectedLocationsFacet=300;301," in q["finder"]:
        rows = [r for r in rows if r[0] != "72"]
    return {"items": [{"TotalJobsCount": len(rows) if "selectedLocationsFacet" in q["finder"] else 900,
                       "locationsFacet": [{"Id": 100, "Name": "United States"}, {"Id": 300, "Name": "Switzerland"},
                                          {"Id": 301, "Name": "Canada"}, {"Id": 302, "Name": "Geneva, Switzerland"}],
                       "requisitionList": [{"Id": i, "Title": t, "PrimaryLocation": p, "PrimaryLocationCountry": c,
                                            "secondaryLocations": [{"Name": n, "CountryCode": k} for n, k in more]}
                                           for i, t, p, c, more in rows]}]}


def fake_urlopen(req, timeout=30):
    url, body = req.full_url, json.loads(req.data) if req.data else None
    host = urlparse(url).hostname
    calls.append((Clock.now, host, url, body))
    if url.endswith("/robots.txt"):
        if host == "nestle.test" and len([c for c in calls if c[1] == host]) == 1:
            raise TimeoutError("The read operation timed out")                          # asked again, nothing is lost
        if host in robots:
            return io.BytesIO(robots[host].encode())
        raise bad(url, 404)
    if host == "allianz.test":
        return io.BytesIO(json.dumps(phenom(url, body)).encode())
    if host in ("nestle.test", "swissre.test"):
        return io.BytesIO(successfactors(url, host == "nestle.test").encode())
    if host == "dell.test":
        return io.BytesIO(json.dumps(oracle(url)).encode())
    if host == "bayer.test" or (host == "vodafone.test" and "/api/apply/" in url):
        return io.BytesIO(json.dumps(eightfold(url)).encode())
    if host == "vodafone.test" and url.endswith("/careers"):
        return io.BytesIO(b'<code>{&#34;domain&#34;: &#34;vodafone.com&#34;, &#34;theme&#34;: 1}</code>')
    if host == "vodafone.test":
        raise bad(url, 403, b'{"message": "PCSX is not enabled for this user."}')
    raise bad(url, 429 if host == "orange.test" else 403)


workday._urlopen = fake_urlopen
seeds = folder / "none.csv"
seeds.write_text("company,url\n", encoding="utf-8")
table = folder / "others.csv"
table.write_text("""company,system,url
Allianz,phenom,https://allianz.test/global/en
Nestlé,successfactors,https://nestle.test
Swiss Re,successfactors,https://swissre.test
Bayer,eightfold,https://bayer.test/careers?domain=bayer.com
Vodafone Group,eightfold,https://vodafone.test/careers
Heineken,successfactors,https://heineken.test
ABB,phenom,https://abb.test/us/en
Orange,phenom,https://orange.test/gb/en
Dell Technologies,oracle,https://dell.test/hcmUI/CandidateExperience/en/sites/CX_9
""", encoding="utf-8")
robots["heineken.test"] = "User-agent: *\nDisallow: /search"
robots["nestle.test"] = "User-agent: *\nDisallow: /talentcommunity/"
robots["bayer.test"] = "User-agent: *\nDisallow: /\nAllow: /careers\nAllow: /api/pcsx\nCrawl-delay: 4"
real_sites = careers.Sites
careers.Sites = lambda c, i: real_sites(c, i, seeds=seeds, others=table)

got = careers.run_careers_discovery(conn=conn)
rows = {(r["company"], r["title"]): dict(r) for r in conn.execute("SELECT * FROM jobs")}
assert set(rows) == {("Allianz", "Head of Omnichannel"), ("Nestlé", "Head of Connected Consumer Experience"),
                     ("Nestlé", "Brand Director"), ("Swiss Re", "Marketing Director"), ("Bayer", "Marketing Director Europe"),
                     ("Vodafone Group", "Marketing Director Europe"), ("Dell Technologies", "Marketing Director"),
                     ("Dell Technologies", "Head of Growth Marketing")}, rows.keys()     # no intern, no Texas, no India
assert all(len(r["full_description"]) > 1000 and r["fit_score"] is None for r in rows.values())
r = rows[("Nestlé", "Head of Connected Consumer Experience")]
assert (r["country"], r["location"]) == ("Switzerland", "Vevey, VD, Switzerland"), r["location"]
assert r["url"] == "https://nestle.test/job/Head-of-Connected-Consumer-Experience/1200000001/"
assert rows[("Allianz", "Head of Omnichannel")]["url"] == "https://allianz.test/global/en/job/P1"
assert rows[("Bayer", "Marketing Director Europe")]["location"] == "Zurich,Zurich,Switzerland"
dell = rows[("Dell Technologies", "Marketing Director")]
assert (dell["url"], dell["location"], dell["country"]) == \
    ("https://dell.test/hcmUI/CandidateExperience/en/sites/CX_9/job/71", "Geneva, Switzerland", "Switzerland"), dict(dell)
assert "MBA" in dell["full_description"] and rows[("Dell Technologies", "Head of Growth Marketing")]["location"] == "Geneva"
assert got["new"] == 8 and got["left"] == 1 and got["bad"] == 2, got                    # Orange is asked again another time
assert [c[3]["selected_fields"] for c in calls if c[1] == "allianz.test" and c[3] and c[3]["ddoKey"] == "refineSearch"] == \
    [{}, {"country": ["Switzerland"]}] * 2                                               # only the client's countries are read
assert not any("/search" in c[2] for c in calls if c[1] == "heineken.test")             # robots.txt says no: not searched
for host in {c[1] for c in calls}:
    times = [c[0] for c in calls if c[1] == host]
    assert all(b - a >= 2 - 1e-6 for a, b in zip(times, times[1:])), host              # never faster than one request every 2 s

calls.clear()
again = careers.run_careers_discovery(conn=conn)
assert again["new"] == 0 and {c[1] for c in calls} == {"orange.test"}, {c[1] for c in calls}

# ── already known through Workday: Phenom is only its front page ──
conn.execute("DELETE FROM jobs")
conn.execute("INSERT INTO jobs (url, title, company) VALUES ('https://x.wd3.myworkdayjobs.com/en-US/Ext/job/Basel/P1', 'H', 'Allianz')")
conn.commit()
(folder / "careers_sites.json").unlink()
sites = careers.Sites(conn, build_company_index(client_companies(client_settings())))
terms = careers.title_terms(["Global Marketing Director"])
site = sites.others["Allianz"][0]
known = {"https://x.wd3.myworkdayjobs.com/en-US/Ext/job/Basel/P1"}
assert careers.search_other(sites, site, ["marketing"], terms, client_settings(), known) == ([], True)
sites._add("Allianz", "https://allianz.wd3.myworkdayjobs.com/Ext/job/Basel/P1")
assert site in sites.not_on_workday() and not sites.on_workday()                                    # searched once, not on Workday
sites.note(site, False, "HTTP 403")
assert {s["name"] for s in sites.on_workday()} == {"Allianz"}                                       # Workday when the other fails
sites.note(site, True)

sites._add("Dell", "https://dell.wd1.myworkdayjobs.com/External/job/Dublin/Old_R1")                    # an old link
sites._add("Dell", "https://dell.test/hcmUI/CandidateExperience/en/sites/Students/job/5")
dell = sites.others["Dell Technologies"]
assert len(dell) == 1 and dell[0]["site_id"] == "CX_9" and dell[0] in sites.not_on_workday()            # Oracle is searched all the same

# ── one role ──
find = careers.find_role
got = find(sites, "Allianz SE", "Head of Omnichannel", "Basel, Switzerland")
assert got == {"status": "candidate", "links": ["https://allianz.test/global/en/job/P1", "https://allianz.test/global/en/job/XXP1GLOBAL"]}, got
assert find(sites, "Swiss Re", "Marketing Director", "Vevey, Switzerland")["links"] == ["https://swissre.test/job/Marketing-Director/1200000001/"]
assert find(sites, "Dell", 'Marketing Director; "EMEA"', "Dublin, Ireland")["status"] == "absent"
assert find(sites, "Dell", "Marketing Director", "Dublin, Ireland")["links"] == [dell[0]["base_url"] + "/hcmUI/CandidateExperience/en/sites/CX_9/job/71"]
assert find(sites, "Bayer AG", "Head of Growth", "Zurich")["status"] == "absent"
assert find(sites, "ABB", "Head of Growth", "Zurich")["status"] == "unknown"                            # does not answer programs

# ── a site that has moved finds nothing at all ──
workday._urlopen = lambda req, timeout=30: io.BytesIO(b'{"data": {"positions": [], "count": 0}}')
systems._robots["https://moved.test"] = []
moved = {**systems.parse_site("https://moved.test/careers?domain=x.test", "eightfold"), "name": "Bayer"}
assert careers.search_other(sites, moved, ["marketing"], {"marketing"}, client_settings(), set()) == ([], False)
assert not sites.usable(moved)

# ── the list that comes with the tool: every address is readable and every employer is on the client's list ──
shipped = real_sites(conn, sites.index)
assert sum(len(v) for v in shipped.others.values()) >= 35 and all(s["name"] == n for n, ss in shipped.others.items() for s in ss)
print("career systems OK")
