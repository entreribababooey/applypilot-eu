"""Job list for a client who applies himself: matching postings with links that were checked.

A posting goes into the client's Excel file only when its page was opened and shows the job title,
a way to apply and no sign that it is closed. The employer's own page is preferred over a job board.
Everything that could not be confirmed goes into a second file for the operator, with the reason;
`applypilot client link` records what he found by hand.
"""

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

from applypilot import config
from applypilot.apply.duplicates import same_employer, title_key
from applypilot.apply.prompt import is_sign_in_wall
from applypilot.client import (
    BOARD_ONLY_PENALTY, EXCLUDED_PREFIX, UNLISTED_RANK, _company_rank, _fold, apply_client_filters,
    build_company_index, client_companies, client_countries, client_settings, compute_priority, job_country,
    asks_size, parse_employees, salary_in_text,
)
from applypilot.database import get_connection

log = logging.getLogger(__name__)

RECHECK_AFTER_HOURS = 24        # an automatic check is good for a day
MANUAL_VALID_HOURS = 24 * 7     # what the operator confirmed by hand, for a week
SHORT_DESCRIPTION = 1000        # below this a posting was scored on a teaser, not on the full text
HOST_PAUSE = {"linkedin.com": 5.0}
DEFAULT_PAUSE = 2.0

_BOARD_HOSTS = {"linkedin.com": "LinkedIn", "indeed.com": "Indeed", "glassdoor.com": "Glassdoor",
                "welcometothejungle.com": "Welcome to the Jungle", "apec.fr": "APEC",
                "francetravail.fr": "France Travail", "jobteaser.com": "JobTeaser"}

CLOSED_MARKERS = [_fold(m) for m in (
    "no longer accepting applications", "no longer available", "no longer open", "no longer active",
    "this job has expired", "job posting has expired", "this posting has expired", "position has been filled",
    "job has been filled", "this job is closed", "this position is closed", "vacancy has closed", "job not found",
    "the page you are looking for doesn't exist", "the job you are looking for is no longer",
    "n'accepte plus de candidatures", "n'est plus disponible", "n'est plus en ligne", "offre expirée",
    "cette offre a expiré", "offre a été pourvue", "poste a été pourvu", "offre clôturée",
    "nicht mehr verfügbar", "nicht mehr aktiv", "nimmt keine bewerbungen mehr", "stelle ist bereits besetzt",
    "niet langer beschikbaar", "accepteert geen sollicitaties meer", "vacature is gesloten",
)]

_READ_PAGE = r"""() => {
  const apply = /(^|[^a-z])(apply|postuler|postulez|je postule|candidater|bewerben|solliciteer|solliciteren|candidati)([^a-z]|$)/i;
  const shown = (e) => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const label = (e) => (e.innerText || e.value || e.getAttribute("aria-label") || "").trim();
  const heads = [document.title, ...[...document.querySelectorAll("h1,h2")].slice(0, 12).map((e) => e.innerText || "")];
  const off = document.querySelector("code#applyUrl");
  return {
    text: (document.body ? document.body.innerText : "").slice(0, 60000),
    heads: heads.join(" | "),
    h1: [document.title, ...[...document.querySelectorAll("h1")].map((e) => e.innerText || "")].join(" | "),
    apply: [...document.querySelectorAll("a,button,input[type=submit],input[type=button],[role=button]")]
      .some((e) => shown(e) && label(e).length < 60 && apply.test(label(e))),
    offsite: off ? off.innerHTML : "",
    links: [...document.querySelectorAll("a[href]")].slice(0, 800)
      .map((e) => [(e.innerText || e.getAttribute("aria-label") || "").trim().slice(0, 200), e.href])
      .filter((x) => x[0] && x[1].startsWith("http")),
  };
}"""


# ── reading one page ─────────────────────────────────────────────────────────

def board_name(url: str | None) -> str | None:
    """Name of the job board a link belongs to, None for the employer's own site (or its ATS)."""
    host = (urlparse(str(url or "")).hostname or "").lower()
    for h, name in _BOARD_HOSTS.items():
        if host == h or host.endswith("." + h) or (h == "indeed.com" and ".indeed." in f".{host}"):
            return name
    return None


def offsite_url(code_html: str) -> str | None:
    """The employer's link that a public LinkedIn posting carries for its Apply button."""
    m = re.search(r"https?://[^\s\"'<>]+", unescape_html(code_html or ""))
    if not m:
        return None
    url = m.group(0)
    inner = parse_qs(urlparse(url).query).get("url")      # .../externalApply/123?url=<employer link>
    url = inner[0] if inner else url
    return url if url.startswith("http") and not board_name(url) else None


def unescape_html(text: str) -> str:
    import html
    return html.unescape(text)


def has_title(info: dict, title: str) -> bool:
    key = title_key(title)
    if not key:
        return False
    if f" {key} " in f" {title_key(info.get('text'))} " or f" {key} " in f" {title_key(info.get('heads'))} ":
        return True
    words = [w for w in key.split() if len(w) > 2]
    heads = set(title_key(info.get("heads")).split())
    return len(words) >= 3 and sum(w in heads for w in words) >= 0.8 * len(words)


def closed_marker(info: dict) -> str | None:
    text = f" {_fold(info.get('text'))} "
    return next((m for m in CLOSED_MARKERS if f" {m} " in text), None)


def judge(info: dict, title: str) -> tuple[str, str]:
    """("live" | "closed" | "unsure", reason) for a page that was opened."""
    status = info.get("status") or 0
    if info.get("error"):
        return "unsure", f"页面打不开：{info['error']}"
    if status in (404, 410, 451):
        return "closed", f"页面已不存在 (HTTP {status})"
    if status >= 400:
        return "unsure", f"网站拒绝自动访问 (HTTP {status})"
    if is_sign_in_wall(info.get("url")):
        return "unsure", "LinkedIn 要求登录，看不到职位"
    marker = closed_marker(info)
    if marker:
        return "closed", f"页面写明已关闭（{marker}）"
    if not has_title(info, title):
        return "unsure", "页面上没找到这个职位名"
    if title_links(info, title) and f" {title_key(title)} " not in f" {title_key(info.get('h1'))} ":
        return "unsure", "打开的是职位列表，不是这个职位的页面"
    if not info.get("apply"):
        return "unsure", "页面上没找到申请按钮"
    return "live", ""


def read_page(page, url: str, title: str, timeout: float = 15.0) -> dict:
    """Open a link and wait until the posting is rendered (career sites build the page with scripts)."""
    info: dict = {"url": url, "status": 0, "text": "", "heads": "", "apply": False, "offsite": ""}
    try:
        resp = page.goto(url, timeout=45000, wait_until="domcontentloaded")
        info["status"] = resp.status if resp else 0
    except Exception as e:
        info["error"] = "超时" if "timeout" in str(e).lower() else str(e).splitlines()[0][:120]
        return info
    end = time.time() + timeout
    while True:
        parts = []
        for frame in page.frames[:8]:             # some ATS (iCIMS) keep the posting in a frame
            try:
                parts.append(frame.evaluate(_READ_PAGE))
            except Exception:                     # a frame that navigates or is cross-origin restricted
                continue
        info["links"] = [tuple(x) for p in parts for x in p["links"]]
        info.update(url=page.url, text="\n".join(p["text"] for p in parts), heads=" | ".join(p["heads"] for p in parts),
                    h1=" | ".join(p["h1"] for p in parts),
                    apply=any(p["apply"] for p in parts), offsite=next((p["offsite"] for p in parts if p["offsite"]), ""))
        verdict = judge(info, title)[0]
        if verdict != "unsure" or info["status"] >= 400 or is_sign_in_wall(info["url"]) or time.time() >= end:
            if verdict == "live":
                from applypilot.enrichment.detail import extract_description_deterministic
                info["desc"] = extract_description_deterministic(page) or info["text"]
            return info
        time.sleep(1)


class LinkChecker:
    """Opens links one after the other in one browser, politely; stops asking a site that refuses."""

    def __init__(self) -> None:
        self._last: dict[str, float] = {}
        self._refused: dict[str, int] = {}

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        from applypilot.enrichment.detail import UA
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(headless=True)
        except Exception:                         # Playwright's own browser not installed: use Chrome
            self._browser = self._pw.chromium.launch(headless=True, channel="chrome")
        self._page = self._browser.new_context(user_agent=UA, locale="en-GB").new_page()
        return self

    def __exit__(self, *exc) -> None:
        self._browser.close()
        self._pw.stop()

    def open(self, url: str, title: str) -> dict:
        host = (urlparse(url).hostname or "").lower()
        site = next((h for h in _BOARD_HOSTS if host.endswith(h)), host)
        if self._refused.get(site, 0) >= 2:
            return {"url": url, "status": 429, "text": "", "heads": "", "apply": False, "offsite": ""}
        pause = HOST_PAUSE.get(site, DEFAULT_PAUSE) - (time.time() - self._last.get(site, 0))
        if pause > 0:
            time.sleep(pause)
        info = read_page(self._page, url, title)
        self._last[site] = time.time()
        refused = info["status"] in (403, 429) or is_sign_in_wall(info["url"])
        self._refused[site] = self._refused.get(site, 0) + 1 if refused else 0
        return info


    def search(self, url: str, title: str) -> list[str] | None:
        """Links with the job title on an employer's search page; None when the page did not answer."""
        info = self.open(url, title)
        if info.get("error") or (info.get("status") or 0) >= 400:
            return None
        return title_links(info, title)


def title_links(info: dict, title: str) -> list[str]:
    """Links whose text is the job title (alone, or as the first line of a result card)."""
    key = title_key(title)
    here = str(info.get("url") or "").split("#")[0].split("?")[0].rstrip("/")
    out = [href for text, href in info.get("links") or []
           if key and key in (title_key(text), title_key(text.splitlines()[0])) and not board_name(href)
           and href.split("#")[0].split("?")[0].rstrip("/") != here]
    return list(dict.fromkeys(out))


# ── one role ─────────────────────────────────────────────────────────────────

_TRACKING = re.compile(r"^(utm_.*|gclid|fbclid|trk|trackingId|refId)$", re.I)


def clean_link(url: str) -> str:
    """The link without advertising parameters; everything that may select the posting stays."""
    parts = urlparse(url)
    if board_name(url) == "LinkedIn":
        job_id = re.search(r"/jobs/view/(?:[^/?]*-)?(\d{6,})", parts.path)
        if job_id:
            return f"https://www.linkedin.com/jobs/view/{job_id.group(1)}"
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING.match(k)]
    return url if len(query) == len(parse_qsl(parts.query, keep_blank_values=True)) \
        else urlunparse(parts._replace(query=urlencode(query)))


def check_role(copies: list[dict], open_page, careers=None) -> dict:
    """Find a working link for one role from all its copies.

    Order: the employer's link that came with the posting, the employer's own career site searched
    for the title (`careers(company, title, location)`), then the job boards. Returns
    {status, link, note, text}."""
    title = copies[0]["title"]
    employer, boards = [], []
    for c in copies:
        app = c.get("application_url")
        if app and str(app).startswith("http") and not is_sign_in_wall(app):
            (boards if board_name(app) else employer).append(app)
        (boards if board_name(c["url"]) else employer).append(c["url"])
    employer, boards = list(dict.fromkeys(employer)), list(dict.fromkeys(boards))
    seen: set[str] = set()
    notes: list[tuple[str, str]] = []
    closed: dict | None = None

    def own_site(url: str) -> dict | None:
        nonlocal closed
        todo = [url]
        while todo and len(seen) < 12:
            u = todo.pop(0)
            if u in seen:
                continue
            seen.add(u)
            info = open_page(u, title)
            status, why = judge(info, title)
            if status == "live" and not board_name(info["url"]):
                return {"status": "live", "link": clean_link(info["url"]), "note": "", "text": info.get("desc") or info["text"]}
            if status == "closed":
                closed = closed or {"status": "closed", "link": u, "note": why, "text": ""}
            else:
                notes.append(("unsure", f"公司官网：{why}"))
                if u == url:                      # sent to a list of openings: the role may be linked there
                    todo += title_links(info, title)[:2]
        return None

    for url in employer:
        found = own_site(url)
        if found:
            return found
    absent = False
    if careers:
        got = careers(copies[0]["company"], title, copies[0]["location"])
        if got["status"] == "live":
            return {"status": "live", "link": clean_link(got["link"]), "note": "", "text": got.get("text", "")}
        for url in got.get("links") or []:
            found = own_site(url)
            if found:
                return found
        absent = got["status"] == "absent"
    if closed:
        return closed
    fallback = None
    for url in boards:
        if fallback:
            break
        seen.add(url)
        info = open_page(url, title)
        status, why = judge(info, title)
        if status == "live":
            direct = offsite_url(info.get("offsite", ""))
            if direct and direct not in seen:
                found = own_site(direct)
                if found:
                    return found
                if closed:
                    return closed
            fallback = {"status": "live", "link": clean_link(info["url"]), "note": "",
                        "text": info.get("desc") or info["text"]}
        else:
            notes.append((status, f"{board_name(url) or '网站'}：{why}"))
    if fallback:
        return fallback
    if notes and all(k == "closed" for k, _ in notes):
        return {"status": "closed", "link": copies[0]["url"], "note": notes[0][1], "text": ""}
    if absent:
        notes.insert(0, ("unsure", "公司官网搜不到这个职位，可能已关闭"))
    return {"status": "unsure", "link": (employer or boards)[0],
            "note": "；".join(dict.fromkeys(w for k, w in notes if k == "unsure")), "text": ""}


# ── the list ─────────────────────────────────────────────────────────────────

def matching_jobs(conn, min_score: int) -> list[dict]:
    rows = conn.execute(
        "SELECT url, title, company, site, strategy, salary, location, country, fit_score, score_reasoning, "
        "full_description, application_url, priority_rank, link_status, link_url, link_note, link_checked_at, "
        "link_manual, exported_at, discovered_at, company_employees FROM jobs WHERE fit_score >= ? "
        "AND (score_reasoning IS NULL OR score_reasoning NOT LIKE ?) AND COALESCE(apply_status, '') != 'applied'",
        (min_score, EXCLUDED_PREFIX + "%")).fetchall()
    # The client can use his own LinkedIn account: no penalty for postings that are only there
    return sorted((dict(r) for r in rows), key=lambda r: (r["priority_rank"] is None,
                                                          (r["priority_rank"] or 0) % BOARD_ONLY_PENALTY, -r["fit_score"]))


def _same_role(a, b, index: list, any_city: bool = False) -> bool:
    """Same title, employer and city."""
    return title_key(a["title"]) == title_key(b["title"]) and bool(same_employer(a["company"], b["company"], index)) \
        and (any_city or _fold(str(a["location"] or "").split(",")[0]) == _fold(str(b["location"] or "").split(",")[0]))


def open_roles(conn, min_score: int, index: list, any_city: bool = False) -> list[list[dict]]:
    """The matching roles, without those already applied to through another copy."""
    applied = conn.execute("SELECT title, company, location FROM jobs WHERE apply_status = 'applied'").fetchall()
    return [g for g in group_roles(matching_jobs(conn, min_score), index, any_city)
            if not any(_same_role(a, g[0], index, any_city) for a in applied)]


def group_roles(jobs: list[dict], index: list, any_city: bool = False) -> list[list[dict]]:
    """Copies of one role (same title, employer and, unless `any_city`, the same city) together, best rank first."""
    groups: list[list[dict]] = []
    for j in jobs:
        for g in groups:
            if _same_role(g[0], j, index, any_city):
                g.append(j)
                break
        else:
            groups.append([j])
    return groups


def _known(copies: list[dict], recheck: bool, now: datetime) -> dict | None:
    """The stored check of a role when it is still recent (what the operator confirmed comes first)."""
    for c in sorted(copies, key=lambda c: not c["link_manual"]):
        if c["link_status"] not in ("live", "closed") or not c["link_checked_at"]:
            continue
        if c["link_status"] == "closed" and (c["link_manual"] or not recheck):
            return {"status": "closed", "link": c["link_url"], "note": c["link_note"] or "", "text": ""}
        age = now - datetime.fromisoformat(c["link_checked_at"])
        limit = MANUAL_VALID_HOURS if c["link_manual"] else RECHECK_AFTER_HOURS
        if c["link_status"] == "live" and age < timedelta(hours=limit) and (c["link_manual"] or not recheck):
            return {"status": "live", "link": c["link_url"], "note": "", "text": "", "manual": bool(c["link_manual"])}
    return None


def _save_check(conn, copies: list[dict], res: dict, now: datetime) -> None:
    for c in copies:
        conn.execute("UPDATE jobs SET link_status = ?, link_url = ?, link_note = ?, link_checked_at = ?, "
                     "link_manual = 0 WHERE url = ?", (res["status"], res["link"], res["note"], now.isoformat(), c["url"]))
    conn.commit()


def _rescore(conn, urls: list[str], scorer=None) -> None:
    """Score again the postings whose full text was only read now."""
    if not urls:
        return
    log.info("%d posting(s) had only a short description: scoring them again on the full text", len(urls))
    if scorer is None:
        from applypilot.scoring.scorer import run_scoring as scorer
    try:
        scorer()
    except Exception as e:
        log.error("Scoring again failed: %s", e)


def build_list(min_score: int = 6, recheck: bool = False, conn=None, open_page=None, scorer=None,
               progress=lambda msg: None, careers=None) -> dict:
    """{"ready": [...], "check": [...], "closed": [...]}: roles in the client's priority order."""
    conn = conn or get_connection()
    settings = client_settings() or {}
    index = build_company_index(client_companies(settings))
    # A search of your own over a whole country: one role offered in four cities is one line
    any_city = not settings.get("companies_only", True) and not settings.get("locations")
    sized = asks_size(settings)
    now = datetime.now(timezone.utc)
    apply_client_filters(conn)
    compute_priority(conn)

    checker = None
    if open_page is None:
        checker = LinkChecker()
        checker.__enter__()
        open_page = checker.open
    sites = None
    if careers is None:
        from applypilot.discovery.careers import Sites, find_role
        sites = Sites(conn, index)
        careers = lambda company, title, location: find_role(sites, company, title, location, checker)  # noqa: E731
    results: dict[str, dict] = {}
    reread: list[str] = []
    try:
        groups = open_roles(conn, min_score, index, any_city)
        for i, copies in enumerate(groups, 1):
            res = _known(copies, recheck, now)
            if res is None:
                progress(f"[{i}/{len(groups)}] {copies[0]['company'] or '?'} - {copies[0]['title'][:60]}")
                res = check_role(copies, open_page, careers)
                _save_check(conn, copies, res, now)
            longest = max(len(c["full_description"] or "") for c in copies)
            if res["status"] == "live" and longest < SHORT_DESCRIPTION and not res.get("manual"):
                if len(res["text"]) >= SHORT_DESCRIPTION:
                    for c in copies:
                        conn.execute("UPDATE jobs SET full_description = ?, fit_score = NULL, score_reasoning = NULL, "
                                     "scored_at = NULL WHERE url = ?", (res["text"][:15000], c["url"]))
                        reread.append(c["url"])
                    conn.commit()
                else:
                    res = dict(res, status="unsure", note="职位描述不完整，打分只依据摘要，请看一眼是否合适")
            for c in copies:
                results[c["url"]] = res
    finally:
        if checker:
            checker.__exit__(None, None, None)
        if sites:
            sites.save()
    old = {j["url"]: j for g in groups for j in g}
    _rescore(conn, reread, scorer)
    compute_priority(conn)

    out: dict[str, list] = {"ready": [], "check": [], "closed": [], "dropped": []}
    links: set[str] = set()
    for copies in open_roles(conn, min_score, index, any_city):
        job = copies[0]
        res = results.get(job["url"])
        if res is None:
            continue
        rank, _ = _company_rank(job, index, settings)
        item = {**job, "country": job_country(job) or "", "rank": rank, "link": res["link"], "note": res["note"],
                "location": " / ".join(dict.fromkeys(c["location"] for c in copies if c["location"])) or job["location"],
                "salary": job["salary"] or (salary_in_text(job["full_description"]) if settings.get("salary_in_text") else None),
                "source": board_name(res["link"]) or "公司官网", "urls": [c["url"] for c in copies],
                "new": not any(c["exported_at"] for c in copies)}
        if res["status"] == "live" and res["link"] in links:
            continue                              # two boards leading to one page of the employer
        links.add(res["link"])
        if res["status"] == "live" and not item["country"] and client_countries(settings) and not res.get("manual"):
            out["check"].append({**item, "note": "链接有效，但看不出在哪个国家，请看一眼"})
            continue
        if res["status"] == "live" and sized and rank >= UNLISTED_RANK and not res.get("manual") \
                and not any(parse_employees(c["company_employees"]) for c in copies):
            out["check"].append({**item, "note": f"链接有效，但查不到公司有多少人（要 {int(settings['min_employees']):,} 人以上）"})
            continue
        out[{"live": "ready", "closed": "closed"}.get(res["status"], "check")].append(item)
    for u in reread:                              # full text read, but scoring again did not work
        r = conn.execute("SELECT fit_score, score_reasoning FROM jobs WHERE url = ?", (u,)).fetchone()
        j = old[u]
        if r and r["fit_score"] and r["fit_score"] < min_score:
            out["dropped"].append(j)
        elif r and not r["fit_score"]:
            out["check"].append({**j, "country": job_country(j) or "", "rank": UNLISTED_RANK, "urls": [u], "new": True,
                                 "link": results[u]["link"], "source": board_name(results[u]["link"]) or "公司官网",
                                 "note": "链接有效，但重新打分失败，请看一眼是否合适"})
    return out


def _rank_label(item: dict, settings: dict) -> object:
    if asks_size(settings) and item.get("company_employees"):
        return item["company_employees"]
    if item["rank"] <= 500:
        return item["rank"]
    if settings.get("company_preset") and item["rank"] < UNLISTED_RANK:
        return "Euronext 100"
    return ""


def write_xlsx(path: Path, items: list[dict], settings: dict, check: bool = False) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    cols = [("国家", 14), ("公司", 24), ("公司人数 / 500强排名" if asks_size(settings) else "500强排名", 12), ("职位", 46), ("地点", 26), ("薪资", 24), ("匹配度 (1-10)", 13),
            ("投递链接", 60), ("链接来源", 14)]
    cols += [("需要确认的原因", 60)] if check else [("匹配的经验和技能", 60), ("链接核实日期", 14), ("本次新增", 10)]
    wb = Workbook()
    ws = wb.active
    ws.title = "待确认" if check else "可投递职位"
    ws.append([c for c, _ in cols])
    for it in items:
        row = [it["country"], it["company"], _rank_label(it, settings), it["title"], it["location"],
               it["salary"] or "未注明", it["fit_score"], it["link"], it["source"]]
        if check:
            row.append(it["note"])
        else:
            row += [str(it["score_reasoning"] or "").splitlines()[0] if it["score_reasoning"] else "",
                    datetime.now().strftime("%Y-%m-%d"), "是" if it["new"] else ""]
        ws.append(row)
        for cell in ws[ws.max_row]:
            cell.alignment = Alignment(vertical="top", wrap_text=True,
                                       horizontal="center" if cell.column in (3, 7) else None)
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"              # text from a web page is never a formula
        link = ws.cell(ws.max_row, 8)
        link.hyperlink, link.font = it["link"], Font(color="0563C1", underline="single")
    for i, (_, width) in enumerate(cols, 1):
        ws.column_dimensions[get_column_letter(i)].width = width
        head = ws.cell(1, i)
        head.font, head.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3864")
        head.alignment = Alignment(vertical="center", wrap_text=True)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    ws.page_setup.orientation, ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = "landscape", 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def export(min_score: int = 6, recheck: bool = False, new_only: bool = False, conn=None, open_page=None, scorer=None,
           progress=lambda msg: None, careers=None) -> dict:
    """Check the links and write the files. Returns the lists plus "file" and "check_file"."""
    conn = conn or get_connection()
    settings = client_settings() or {}
    out = build_list(min_score, recheck, conn, open_page, scorer, progress, careers)
    if new_only:
        out["ready"] = [i for i in out["ready"] if i["new"]]
    stem = f"{config.APP_DIR.name}_{datetime.now():%Y-%m-%d}"
    folder = config.APP_DIR / "exports"
    for name in (f"{stem}_jobs.xlsx", f"{stem}_to_check.xlsx"):      # today's earlier version is out of date
        (folder / name).unlink(missing_ok=True)
    out["file"] = write_xlsx(folder / f"{stem}_jobs.xlsx", out["ready"], settings) if out["ready"] else None
    out["check_file"] = write_xlsx(folder / f"{stem}_to_check.xlsx", out["check"], settings, True) if out["check"] else None
    stamp = datetime.now(timezone.utc).isoformat()
    for it in out["ready"]:
        for u in it["urls"]:
            conn.execute("UPDATE jobs SET exported_at = COALESCE(exported_at, ?) WHERE url = ?", (stamp, u))
    conn.commit()
    return out


def _same_posting(conn, posting: str) -> list:
    """Rows of a posting, found by any link the list may have shown for it."""
    job_id = re.search(r"(\d{6,})", clean_link(posting).rsplit("/", 1)[-1]) if board_name(posting) == "LinkedIn" else None
    like = f"%linkedin.com/%{job_id.group(1)}%" if job_id else posting
    return conn.execute("SELECT url FROM jobs WHERE url = ? OR url LIKE ? OR link_url = ? OR application_url = ?",
                        (posting, like, posting, posting)).fetchall()


def set_applied(posting: str, conn=None) -> int:
    """You applied yourself: the posting, with its copies, leaves the list."""
    conn = conn or get_connection()
    rows = _same_posting(conn, posting)
    now = datetime.now(timezone.utc).isoformat()
    conn.executemany("UPDATE jobs SET apply_status = 'applied', applied_at = ?, apply_error = NULL WHERE url = ?",
                     [(now, r["url"]) for r in rows])
    conn.commit()
    return len(rows)


def set_link(posting: str, link: str | None = None, closed: bool = False, conn=None) -> int:
    """Record what the operator saw by hand: the posting works (optionally at another link), or is closed."""
    conn = conn or get_connection()
    rows = _same_posting(conn, posting)
    if link and (not link.startswith("http") or is_sign_in_wall(link)):
        raise ValueError("--to must be the web address of the posting itself")
    now = datetime.now(timezone.utc).isoformat()
    for r in rows:
        conn.execute("UPDATE jobs SET link_status = ?, link_url = ?, link_note = ?, link_checked_at = ?, link_manual = 1 "
                     "WHERE url = ?", ("closed" if closed else "live", link or posting,
                                       "closed (seen by hand)" if closed else "", now, r["url"]))
    conn.commit()
    return len(rows)
