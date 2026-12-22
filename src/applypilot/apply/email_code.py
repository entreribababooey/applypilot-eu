"""Email verification codes, handed over by a person.

Career sites email a code (or a link) to the candidate. The agent has no access to a client's
mailbox, and Google often refuses to sign in to Gmail in a browser driven by a program. So the agent
runs `applypilot ask-code`, which waits, and the person running ApplyPilot types what the email says:

    applypilot client code NAME 123456        (a client)
    applypilot code 123456                    (your own applications)

One request file per worker in the data folder; the answer is deleted as soon as the agent has it.
"""

import json
import os
import re
import time
from pathlib import Path

from applypilot import config

FRESH_SECONDS = 20 * 60      # an older request belongs to a run that is over


class CodeError(ValueError):
    """The code cannot be handed over; the message says why."""


def _paths(folder: Path | None = None, worker: str | None = None) -> tuple[Path, Path]:
    base = Path(folder or config.APP_DIR)
    w = re.sub(r"\D", "", str(worker if worker is not None else os.environ.get("APPLYPILOT_WORKER", "0"))) or "0"
    return base / f".email_code_request_{w}.json", base / f".email_code_answer_{w}.json"


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def clear(folder: Path | None = None, worker: str | None = None) -> None:
    for p in _paths(folder, worker):
        p.unlink(missing_ok=True)


def parse_answer(text: str) -> tuple[str, str]:
    """("CODE", "123456"), ("LINK", "https://...") or ("DONE", "") from what the person typed."""
    t = str(text or "").strip().strip("\"'")
    if t.lower() in ("done", "ok"):
        return "DONE", ""
    if re.fullmatch(r"https://\S+", t):
        return "LINK", t
    code = re.sub(r"\s+", "", t)
    if re.fullmatch(r"[A-Za-z0-9-]{3,20}", code):
        return "CODE", code
    raise CodeError("Give the code from the email (e.g. 123456), its https:// link, or the word done.")


def command_hint(folder: Path | None = None) -> str:
    """The command that answers a request, for the data folder in use."""
    from applypilot.client_setup import CLIENTS_ROOT
    base = Path(folder or config.APP_DIR)
    return f"applypilot client code {base.name} CODE" if base.parent == CLIENTS_ROOT else "applypilot code CODE"


def ask(site: str, note: str = "", wait: float = 240, poll: float = 1.0) -> str:
    """Agent side: wait for the answer. Returns one line the agent reads."""
    request, answer = _paths()
    if _read(request) is None:
        answer.unlink(missing_ok=True)
    _write(request, {"site": site, "note": note, "asked_at": time.time()})
    end = time.time() + wait
    while True:
        got = _read(answer)
        if got:
            clear()
            kind, value = got.get("kind"), got.get("value", "")
            if kind == "DONE":
                return "EMAIL_DONE the person dealt with it in this browser: take a snapshot and continue"
            return f"EMAIL_{kind}={value}"
        if time.time() >= end:
            return "EMAIL_WAITING no answer yet: run the same command again (4 times at most in total)"
        time.sleep(poll)


def pending(folder: Path | None = None) -> list[dict]:
    """Requests waiting for an answer: [{worker, site, note, asked_at}]."""
    out = []
    for p in sorted(Path(folder or config.APP_DIR).glob(".email_code_request_*.json")):
        data = _read(p)
        if data and time.time() - float(data.get("asked_at") or 0) < FRESH_SECONDS:
            out.append({**data, "worker": p.stem.rsplit("_", 1)[-1]})
    return out


def give(text: str, folder: Path | None = None, worker: str | None = None) -> str:
    """Person side: hand the code, link or "done" to the waiting application. Returns the site's name."""
    kind, value = parse_answer(text)
    waiting = [r for r in pending(folder) if worker is None or r["worker"] == str(worker)]
    if not waiting:
        raise CodeError("No application is waiting for a code right now.")
    if len(waiting) > 1:
        raise CodeError("Several applications are waiting; add --worker N: "
                        + ", ".join(f"{r['worker']} = {r['site']}" for r in waiting))
    _write(_paths(folder, waiting[0]["worker"])[1], {"kind": kind, "value": value})
    return waiting[0]["site"]
