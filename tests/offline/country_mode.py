"""Offline test of the country-first client mode: built-in company list, recruiters, currencies,
country priority, Iceland/Monaco LinkedIn-only searches. Mock LLM, temp folders, no network."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from _common import SRC

PART = sys.argv[1] if len(sys.argv) > 1 else "A"
COUNTRIES = "Switzerland\nIreland\nIceland\nLuxembourg\nMonaco\nBelgium\nUnited Kingdom\nFrance"
ALL9 = ["Switzerland", "Ireland", "Iceland", "Luxembourg", "Monaco", "Belgium", "United Kingdom", "France", "Canada"]

if PART == "A":
    root = Path(tempfile.mkdtemp())
    operator = root / "operator"; operator.mkdir()
    (operator / "api_keys.env").write_text("GEMINI_API_KEY=AIzaTEST\n")
    os.environ["APPLYPILOT_DIR"] = str(operator)
    os.environ["HOME"] = str(root)
    sys.path.insert(0, SRC)
    from applypilot import client, client_setup

    # ── built-in list and matching ──
    preset = client.load_preset("global500_euronext100")
    assert len(preset) == 569 and preset[0]["name"] == "Amazon.com" and preset[-1]["rank"] == 569
    idx = client.build_company_index(client.client_companies({"company_preset": "global500_euronext100"}))
    m = lambda c: (client.match_company(c, idx) or (None, None))[0]
    cases = {"Nestlé S.A.": 93, "Roche Diagnostics": 176, "La Roche-Posay": None, "Target Recruitment": None,
             "Target": 96, "Orange Business": 344, "Orange Bank": None, "UBS": 172, "Credit Suisse": 172,
             "LVMH Moët Hennessy Louis Vuitton": 126, "Air Liquide": 501, "Glencore": 24, "Zurich Airport": None,
             "Zurich Insurance": 202, "Total Energies": 40, "Société Générale CIB": 103, "Progressive Recruitment": None,
             "Nationwide Building Society": None, "Accenture": 204, "Medtronic": 496, "KBC": 505,
             "Google": 8, "Shell Energy": 22, "Shelley Ltd": None, "Michael Page": None,
             # the short names that employers use on LinkedIn
             "Citi": 45, "Citi Logistics": None, "Scotiabank": 290, "TD": 140, "TD Williamson": None, "BMO": 273, "MSD": 225,
             "Lloyds Bank": 148, "Halifax Regional Water": None, "Sky": 79, "Sky Harbour": None, "Samsung": 26, "Zurich": 202,
             "Goldman Sachs": 77, "Novo": 333, "Schneider": 348, "Cisco": 268, "TAG Heuer": 126, "JPMorganChase": 19,
             # one word of a longer name is another company
             "Archer": None, "Swiss": None, "Capital": None, "Johnson": None, "United": None, "Bank": None, "World": None}
    bad = {c: (m(c), want) for c, want in cases.items() if m(c) != want}
    assert not bad, bad
    assert client.is_recruiter("Michael Page") and client.is_recruiter("Progressive Recruitment")
    assert client.is_recruiter("Heidrick & Struggles") and client.is_recruiter("Acme Executive Search")
    assert not client.is_recruiter("Nestlé") and not client.is_recruiter("Glencore")
    print("preset + matching OK")

    # ── create the client ──
    DRAFT = {"full_name": "Alex Moreau", "email": "alex@example.com", "phone": "+33 6 00 00 00 00",
             "city": "Paris", "country": "France", "current_title": "Head of Data", "years_of_experience": 12,
             "education_level": "Master", "languages": [{"language": "English", "level": "C2"}],
             "skills": {"tools_and_technologies": ["Python"], "methods_and_domains": ["Data strategy"], "certifications": []},
             "candidate_summary": "Head of data", "target_roles": ["Head of Data"], "transferable_roles": [],
             "keywords": {"en": ["Head of Data", "Data Director"], "fr": ["Directeur Data"]}}

    class FakeLLM:
        def chat(self, messages, max_tokens=0, temperature=0):
            return json.dumps(DRAFT)
    _orig = client_setup.draft_from_resume
    client_setup.draft_from_resume = lambda text, llm=None: _orig(text, llm=FakeLLM())
    client_setup.extract_resume_text = lambda pdf: "Alex Moreau, Head of Data. " * 30
    res = client_setup.create_client("Alex Moreau", b"%PDF-1.4 fake", None, "", COUNTRIES, 95000, 150000,
                                     {"email": "alex@example.com", "work_authorization": "EU citizen",
                                      "require_sponsorship": "No", "earliest_start_date": "immediately",
                                      "salutation": "M."},
                                     company_preset="global500_euronext100", priority="country",
                                     accept_recruiters=True)
    import yaml
    folder = Path(res["folder"])
    s = yaml.safe_load((folder / "searches.yaml").read_text())
    c = s["client"]
    assert c["search_by"] == "keywords" and c["priority"] == ["country", "company", "salary", "fit"]
    assert c["countries"] == ["Switzerland", "Ireland", "Iceland", "Luxembourg", "Monaco", "Belgium",
                              "United Kingdom", "France"], c["countries"]
    assert c["company_preset"] == "global500_euronext100" and c["accept_recruiters"] and c["companies"] == []
    locs = {l["location"]: l for l in s["locations"]}
    assert locs["Iceland"]["sites"] == ["linkedin"] and locs["Monaco"]["sites"] == ["linkedin"]
    assert "sites" not in locs["Switzerland"] and locs["Switzerland"]["country_indeed"] == "switzerland"
    assert all(l["whole_country"] for l in s["locations"])
    qs = [q["query"] for q in client.search_queries(s)]
    assert qs and "Amazon.com" not in qs, qs                                # keyword search, not 569 names
    assert client.francetravail_departements(s) == []                      # France as a whole
    print("client created:", res["slug"], "| queries:", qs)

    # career-site account password: set at creation, kept when the client is created again
    pw = json.loads((folder / "profile.json").read_text())["personal"]["password"]
    assert len(pw) == 16
    client_setup.create_client("Alex Moreau", b"%PDF-1.4 fake", None, "", COUNTRIES, 95000, 150000,
                               {"email": "alex@example.com"}, company_preset="global500_euronext100",
                               priority="country", accept_recruiters=True, overwrite=True)
    assert json.loads((folder / "profile.json").read_text())["personal"]["password"] == pw

    # add Canada, stop accepting recruiters, ask for 7-8 years (existing client, no re-creation)
    s2 = client_setup.set_client_locations(folder, "; ".join(ALL9))
    assert s2["client"]["countries"] == ALL9, s2["client"]["countries"]
    can = [l for l in s2["locations"] if l["country"] == "Canada"][0]
    assert can["country_indeed"] == "canada" and can["whole_country"] and "sites" not in can
    fr_q = [q for q in s2["queries"] if q.get("markets")]
    assert all(can["label"] in q["markets"] for q in fr_q), fr_q                 # Québec
    assert client_setup.set_client_option(folder, "accept_recruiters", "false")["accept_recruiters"] is False
    assert client_setup.set_client_option(folder, "experience_years", "7-8")["experience_years"] == [7, 8]
    assert client_setup.set_client_option(folder, "min_employees", "2000")["min_employees"] == 2000
    assert client_setup.set_client_option(folder, "title_words", "PR, pricing")["title_words"] == ["PR", "pricing"]
    pe = client.parse_employees
    assert pe("10,000+") == (10000, None) and pe("1,001 to 5,000") == (1001, 5000) and pe("51-200") == (51, 200)
    assert pe("5k-10k") == (5000, 10000) and pe(12000) == (12000, 12000) and pe("2 000 salariés") == (2000, 2000)
    cl = client_setup.parse_company_list("Company,Rank,Employees\nAcme,12,1500\nBigCo,30,50 000\n".encode(), "x.csv")
    assert cl[0]["employees"] == 1500 and cl[1]["employees"] == 50000 and cl[0]["rank"] == 12, cl
    try:
        client_setup.set_client_option(folder, "nonsense", "1"); raise SystemExit("no error")
    except client_setup.ClientSetupError:
        pass
    print("countries / options OK")

    env = dict(os.environ, APPLYPILOT_DIR=str(folder))
    sys.exit(subprocess.call([sys.executable, __file__, "B"], env=env))

# ── Part B: inside the client's folder ──
sys.path.insert(0, SRC)
from applypilot import client  # noqa: E402
from applypilot.database import init_db, get_connection  # noqa: E402
init_db()
conn = get_connection()
jobs = [  # url, company, location, salary, search country
    ("fr-lvmh", "LVMH", "Paris, France", "€110,000-€130,000/yearly", "France"),
    ("ch-nestle", "Nestlé", "Vevey, VD", "CHF120,000-CHF140,000/yearly", "Switzerland"),
    ("ch-ubs-low", "UBS", "Zürich, ZH", "CHF70,000-CHF80,000/yearly", "Switzerland"),     # 86k EUR < 95k
    ("ch-ubs", "UBS", "Zürich, ZH", None, "Switzerland"),
    ("ch-glencore", "Glencore", "Baar, ZG", "CHF130,000/yearly", "Switzerland"),
    ("ch-agency", "Michael Page", "Geneva, Switzerland", "CHF140,000-CHF160,000/yearly", "Switzerland"),
    ("ch-unlisted", "Small Swiss AG", "Basel, BS", "CHF150,000/yearly", "Switzerland"),
    ("uk-hsbc", "HSBC", "London, England, United Kingdom", "£100,000-£120,000/yearly", "United Kingdom"),
    ("uk-low", "Barclays", "London, England, United Kingdom", "£60,000-£70,000/yearly", "United Kingdom"),  # 84k
    ("ie-accenture", "Accenture", "Dublin, County Dublin, Ireland", "€100,000/yearly", "Ireland"),
    ("de-siemens", "Siemens", "Munich, Bavaria, Germany", "€120,000/yearly", "Switzerland"),   # spill-over
    ("is-marel", "Arion Bank", "Reykjavík, Iceland", None, "Iceland"),                      # not listed
    ("mc-sbm", "Hays Monaco", "Monte-Carlo, Monaco", None, "Monaco"),                       # recruiter
    ("fr-publicis", "Publicis Media", "Paris, France", None, "France"),                     # agency side
    ("fr-accenture", "Accenture", "Paris, France", None, "France"),                         # consulting side
    ("fr-intern", "LVMH", "Paris, France", None, "France"),                                 # internship title
    ("ca-rbc", "RBC", "Toronto, ON", "CA$170,000/yearly", "Canada"),                        # 108,800 EUR
    ("ca-low", "BMO", "Montréal, QC", "CA$120,000/yearly", "Canada"),                      # 76,800 EUR < 95k
    ("ch-roche-10y", "Roche", "Basel, BS", None, "Switzerland"),                            # asks 10+ years
    ("be-argenx", "argenx", "Ghent, Belgium", None, "Belgium"),                             # 1,863 employees
    ("lu-fineco", "FinecoBank", "Luxembourg", None, "Luxembourg"),                          # 1,529 employees
]
for url, comp, loc, sal, country in jobs:
    conn.execute("INSERT INTO jobs (url, title, company, location, salary, site, country, strategy, discovered_at, "
                 "full_description, application_url, detail_scraped_at, fit_score) VALUES (?, 'Head of Data', ?, ?, ?, "
                 "'indeed', ?, 'jobspy', '2026-12-11', 'desc', ?, '2026-12-11', 7)",
                 (url, comp, loc, sal, country, "https://x.test/" + url))
conn.execute("UPDATE jobs SET title = 'STAGE - Assistant Chef de Projet Marketing' WHERE url = 'fr-intern'")
conn.execute("UPDATE jobs SET full_description = 'Minimum 10 years of experience in marketing.' WHERE url = 'ch-roche-10y'")
conn.execute("UPDATE jobs SET full_description = 'You bring 7+ years of experience in B2B marketing.' WHERE url = 'ch-nestle'")
conn.commit()
stats = client.apply_client_filters()
ex = dict(conn.execute("SELECT url, score_reasoning FROM jobs WHERE score_reasoning LIKE 'EXCLUDED%'").fetchall())
assert set(ex) == {"ch-ubs-low", "ch-unlisted", "uk-low", "de-siemens", "is-marel", "fr-publicis", "ch-agency",
                   "fr-accenture", "fr-intern", "ie-accenture", "mc-sbm", "ca-low", "ch-roche-10y", "be-argenx",
                   "lu-fineco"}, ex
assert "1,863 employees" in ex["be-argenx"], ex
assert "10+ years" in ex["ch-roche-10y"] and "Hays" in ex["mc-sbm"], ex
assert "agency" in ex["fr-publicis"] and "level or contract" in ex["fr-intern"], ex
from applypilot.scoring.scorer import build_score_prompt  # noqa: E402
sp = build_score_prompt()
assert "IN-HOUSE ONLY" in sp and "LEVEL FLOOR" in sp and "95,000 EUR" in sp and "EXPERIENCE BAND" in sp and "7-8" in sp
assert "Germany" in ex["de-siemens"] and "86,400 EUR" in ex["ch-ubs-low"], ex
print("excluded:", {k: v[25:95] for k, v in ex.items()})
client.compute_priority()
order = [r[0] for r in conn.execute("SELECT url FROM jobs WHERE priority_rank IS NOT NULL ORDER BY priority_rank")]
for u in order:
    print("  ", u.ljust(14), client.explain_priority(conn.execute("SELECT priority_rank FROM jobs WHERE url=?", (u,)).fetchone()[0]))
# Switzerland first: Glencore (24) > Nestlé (93) > UBS (172) > agency (250); then Ireland, Monaco, UK, France
assert order == ["ch-glencore", "ch-nestle", "ch-ubs", "uk-hsbc", "fr-lvmh", "ca-rbc"], order
print("country priority OK")
