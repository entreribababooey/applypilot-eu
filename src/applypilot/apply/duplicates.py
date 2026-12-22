"""One role, several postings: keep the other copies out of the queue while one is being settled.

Boards carry the same role more than once (Indeed and LinkedIn, or one posting per city). In review
mode the first copy stays "ready_for_review" until the user submits or discards it. Until then a
second copy of the same role at the same employer must not be filled in, or the user could submit
both. Once the first copy is applied, the agent's own duplicate check judges the second one; once it
is discarded, the second copy is available again.
"""

import re
import sqlite3

# Statuses of a copy that is being worked on or waits for the user's decision
OPEN_STATUSES = ("in_progress", "ready_for_review")

_GENDER = re.compile(r"[(\[]?\b[hfmwdxg](?:\s*[/|]\s*[hfmwdxgn]){1,3}\b[)\]]?|\(\s*all genders\s*\)", re.I)


def title_key(title: str | None) -> str:
    """Title without case, accents, punctuation and gender markers ("Chef de projet (F/H)")."""
    from applypilot.client import _fold
    raw = str(title or "")
    return _fold(_GENDER.sub(" ", raw)) or " ".join(raw.lower().split())


def same_employer(a: str | None, b: str | None, index: list | None = None) -> bool | None:
    """True / False, or None when one of the employers is unknown.

    `index`: the client's company index, so that "AXA / France" and "AXA en France" are one employer."""
    from applypilot.client import match_company, normalize_company
    na, nb = normalize_company(a), normalize_company(b)
    if not na or not nb:
        return None
    if na == nb or f"{nb} ".startswith(f"{na} ") or f"{na} ".startswith(f"{nb} "):
        return True
    if index:
        ma, mb = match_company(a, index), match_company(b, index)
        if ma and mb:
            return ma[1] == mb[1]
    return False


def _company_index() -> list:
    try:
        from applypilot.client import build_company_index, client_companies, client_settings
        settings = client_settings()
        return build_company_index(client_companies(settings)) if settings else []
    except Exception:  # a broken client block must not stop the apply queue
        return []


def open_copies(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """(url, title key, company) of the postings in progress or waiting for review."""
    marks = ",".join("?" * len(OPEN_STATUSES))
    rows = conn.execute(f"SELECT url, title, company FROM jobs WHERE apply_status IN ({marks})", OPEN_STATUSES)
    return [(r[0], title_key(r[1]), r[2]) for r in rows.fetchall()]


def split_held(conn: sqlite3.Connection, rows: list) -> tuple[object | None, list]:
    """(first row free to apply to, rows skipped before it because an open copy exists)."""
    copies = open_copies(conn)
    if not copies:
        return (rows[0] if rows else None), []
    index = _company_index()
    held = []
    for row in rows:
        key = title_key(row["title"])
        if key and any(key == k and url != row["url"] and same_employer(row["company"], comp, index)
                       for url, k, comp in copies):
            held.append(row)
            continue
        return row, held
    return None, held
