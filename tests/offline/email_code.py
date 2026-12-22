"""Email codes passed on by a person: no mailbox access for clients, and a known account password."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

root = Path(tempfile.mkdtemp())
folder = root / "ApplyPilot-clients" / "jeanne-martin"
folder.mkdir(parents=True)
os.environ.update(HOME=str(root), APPLYPILOT_DIR=str(folder))

from _common import REPO, RESUME_LINES, SRC  # noqa: E402

os.environ["PYTHONPATH"] = SRC
profile = json.loads((REPO / "examples" / "profile.example.json").read_text(encoding="utf-8"))
profile["personal"].update(full_name="Jeanne Martin", email="jeanne@example.com", password="")
profile["resume_mode"] = "fixed"
(folder / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
(folder / "resume_fixed.txt").write_text("\n".join(RESUME_LINES), encoding="utf-8")
(folder / "resume_fixed.pdf").write_bytes(b"%PDF-1.4 sample")

from applypilot import client_setup, config  # noqa: E402
from applypilot.apply import email_code, launcher, prompt  # noqa: E402
from applypilot.database import init_db  # noqa: E402

init_db()

# ── what the person types ──
assert email_code.parse_answer(" 123 456 ") == ("CODE", "123456")
assert email_code.parse_answer("https://x.test/verify?t=1") == ("LINK", "https://x.test/verify?t=1")
assert email_code.parse_answer("done") == ("DONE", "")
for bad in ("", "12", "http://x.test/a", "the code is 123456, thanks"):
    try:
        email_code.parse_answer(bad)
        raise SystemExit(f"accepted {bad!r}")
    except email_code.CodeError:
        pass


def cli(*args):
    p = subprocess.run([sys.executable, "-m", "applypilot.cli", *args], capture_output=True, text=True, check=False)
    return p.returncode, " ".join((p.stdout + p.stderr).split())


# ── nobody waits -> clear message, nothing stored for later ──
code, out = cli("client", "code", "jeanne-martin", "123456")
assert code == 1 and "No application is waiting" in out, out

# ── the agent asks, the person answers from another terminal ──
got = {}
t = threading.Thread(target=lambda: got.update(r=cli("ask-code", "--site", "Roche careers", "--wait", "30")))
t.start()
for _ in range(100):
    if email_code.pending():
        break
    time.sleep(0.1)
assert email_code.command_hint() == "applypilot client code jeanne-martin CODE"
code, out = cli("client", "code", "jeanne-martin", "123 456")
assert code == 0 and "Roche careers" in out, out
t.join(30)
assert got["r"] == (0, "EMAIL_CODE=123456"), got
assert not list(folder.glob(".email_code*")), "the code must not stay on disk"

# ── no answer yet: the request stays open between two calls, and an answer in the gap is kept ──
assert email_code.ask("Roche careers", wait=0).startswith("EMAIL_WAITING")
email_code.give("https://x.test/verify?t=1")
assert email_code.ask("Roche careers", wait=0) == "EMAIL_LINK=https://x.test/verify?t=1"
email_code.ask("Roche careers", wait=0)
email_code.clear()
assert email_code.pending() == []

# ── prompt ──
job = {"url": "https://x.test/1", "title": "Head of Marketing", "site": "indeed", "fit_score": 8, "location": "Basel",
       "application_url": None, "full_description": "desc", "tailored_resume_path": str(folder / "resume_fixed.txt")}
text = prompt.build_prompt(job=job, tailored_resume="CV", dest_dir=config.APP_DIR / "w", review_mode=True)
assert "ask-code --site" in text and "never open Gmail" in text
assert "mail.google.com" not in text and "candidate's Gmail" not in text
assert "Bash(applypilot ask-code *)" in launcher.build_allowed_tools()
own = dict(profile, resume_mode="")
(folder / "profile.json").write_text(json.dumps(own), encoding="utf-8")
(folder / "cv.pdf").write_bytes(b"%PDF-1.4 sample")
(folder / "cv.txt").write_text("CV", encoding="utf-8")
mine = prompt.build_prompt(job=dict(job, tailored_resume_path=str(folder / "cv.txt")), tailored_resume="CV",
                           dest_dir=config.APP_DIR / "w", review_mode=True)
assert "mail.google.com" in mine and "ask-code --site" in mine      # own mailbox first, then the person
(folder / "profile.json").write_text(json.dumps(profile), encoding="utf-8")

# ── account password: set once, never changed ──
assert client_setup.ensure_account_password(folder) is True
pw = json.loads((folder / "profile.json").read_text(encoding="utf-8"))["personal"]["password"]
assert len(pw) == 16 and any(c.isupper() for c in pw) and any(c.islower() for c in pw)
assert any(c.isdigit() for c in pw) and any(c in "!#%*?" for c in pw)
assert client_setup.ensure_account_password(folder) is False
assert json.loads((folder / "profile.json").read_text(encoding="utf-8"))["personal"]["password"] == pw
print("email code OK")
