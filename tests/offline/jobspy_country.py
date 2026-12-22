"""JobSpy wiring in client mode: per-country sites, country and headcount stored."""
import os
import tempfile

os.environ["APPLYPILOT_DIR"] = tempfile.mkdtemp()
import _common  # noqa: E402,F401  (import path)
import pandas as pd
from applypilot.database import init_db, get_connection
from applypilot.discovery import jobspy as js
init_db()
calls = []
def fake(kwargs, max_retries=2):
    calls.append(kwargs)
    return pd.DataFrame([{"job_url": f"https://ch.indeed.com/{len(calls)}", "title": "Head of Data", "company": "UBS",
                          "location": "Zürich, ZH", "site": kwargs["site_name"][0], "min_amount": 150000,
                          "max_amount": 170000, "currency": "CHF", "interval": "yearly", "description": "x" * 300, "company_num_employees": "10,000+"}])
js._scrape_with_retry = fake
cfg = {"queries": [{"query": "Head of Data", "tier": 1}],
       "locations": [{"location": "Switzerland", "label": "ch", "country_indeed": "switzerland", "country": "Switzerland", "whole_country": True},
                     {"location": "Iceland", "label": "is", "country_indeed": "france", "country": "Iceland", "whole_country": True, "sites": ["linkedin"]}],
       "location_accept": ["Paris"], "client": {"search_by": "keywords", "companies_only": True}}
js._network_up = lambda: True; js._wait_for_network = lambda: True
js._full_crawl(cfg, sites=["indeed", "linkedin"])
assert calls[0]["site_name"] == ["indeed", "linkedin"] and calls[1]["site_name"] == ["linkedin"], [c["site_name"] for c in calls]
rows = get_connection().execute("SELECT url, country, salary FROM jobs ORDER BY url").fetchall()
assert get_connection().execute("SELECT company_employees FROM jobs LIMIT 1").fetchone()[0] == "10,000+"
assert [(r[1]) for r in rows] == ["Switzerland", "Iceland"], [tuple(r) for r in rows]   # not filtered by "Paris"
print([tuple(r) for r in rows]); print("jobspy wiring OK")
