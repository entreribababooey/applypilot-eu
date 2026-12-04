"""Application email drafts (draft-only; never auto-sends).

Some postings have no form: "send your CV to jobs@company.com". Instead of
sending email automatically via SMTP, this module validates the message and
saves a local draft (.eml + .json) in EMAIL_DRAFT_DIR so the user can review
and send it manually.

Guard rails:
  * recipients must be real addresses, at most MAX_RECIPIENTS (+ cc);
  * attachments must be existing PDFs, at most MAX_ATTACHMENTS / MAX_TOTAL_BYTES;
  * one draft per job URL: logs/email_drafts.jsonl (and legacy sent_emails.jsonl)
    prevents duplicates unless force=True;
  * dry_run builds the message and writes nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path

from applypilot import config

LEDGER_PATH = config.LOG_DIR / "sent_emails.jsonl"
DRAFTS_LEDGER_PATH = config.LOG_DIR / "email_drafts.jsonl"
DRAFT_DIR = config.EMAIL_DRAFT_DIR

MAX_RECIPIENTS = 3
MAX_ATTACHMENTS = 5
MAX_TOTAL_BYTES = 15 * 1024 * 1024
MIN_BODY_CHARS = 500   # about 90 words; shorter reads as a throwaway note

_ADDRESS_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")


class EmailError(Exception):
    """Anything that stops the draft from being built; the message is safe to show the agent."""


def sender_identity() -> tuple[str, str]:
    """Resolve (email_address, full_name) from environment or profile.json (no SMTP password needed)."""
    address = os.environ.get("GMAIL_ADDRESS", "").strip()
    sender_name = ""
    try:
        personal = config.load_profile().get("personal", {})
        sender_name = personal.get("full_name", "")
        if not address:
            address = str(personal.get("email", "")).strip()
    except Exception:
        pass
    if not address or not _ADDRESS_RE.match(address):
        raise EmailError("Sender email is not configured (set personal.email in profile.json or GMAIL_ADDRESS)")
    return address, sender_name


def is_configured() -> bool:
    """True when a sender address is available for creating local drafts."""
    try:
        sender_identity()
        return True
    except EmailError:
        return False


def _clean_addresses(values, what: str, limit: int) -> list[str]:
    out: list[str] = []
    for raw in values or ():
        for part in str(raw).replace(";", ",").split(","):
            addr = part.strip().strip("<>")
            if not addr:
                continue
            if not _ADDRESS_RE.match(addr):
                raise EmailError(f"{what} address does not look valid: {addr!r}")
            if addr.lower() not in {a.lower() for a in out}:
                out.append(addr)
    if len(out) > limit:
        raise EmailError(f"too many {what} addresses ({len(out)}); at most {limit}")
    return out


def _check_attachments(paths) -> list[Path]:
    files: list[Path] = []
    total = 0
    for raw in paths or ():
        p = Path(raw).expanduser()
        if not p.is_file():
            raise EmailError(f"attachment not found: {p}")
        if p.suffix.lower() != ".pdf":
            raise EmailError(f"only PDF attachments are allowed: {p.name}")
        total += p.stat().st_size
        files.append(p)
    if len(files) > MAX_ATTACHMENTS:
        raise EmailError(f"too many attachments ({len(files)}); at most {MAX_ATTACHMENTS}")
    if total > MAX_TOTAL_BYTES:
        raise EmailError(f"attachments are {total // (1024 * 1024)} MB; the limit is {MAX_TOTAL_BYTES // (1024 * 1024)} MB")
    return files


def _read_ledger(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def already_sent(job_url: str | None) -> dict | None:
    """The ledger record of an email already sent or drafted for this job URL, if any."""
    if not job_url:
        return None
    for ledger in (DRAFTS_LEDGER_PATH, LEDGER_PATH):
        for rec in _read_ledger(ledger):
            if rec.get("job_url") == job_url:
                return rec
    return None


def sent_emails() -> list[dict]:
    """Every legacy sent-email ledger record, oldest first."""
    return _read_ledger(LEDGER_PATH)


def drafted_emails() -> list[dict]:
    """Every draft ledger record, oldest first."""
    return _read_ledger(DRAFTS_LEDGER_PATH)


def build_message(sender: str, sender_name: str, to: list[str], subject: str, body: str,
                  attachments: list[Path], cc: list[str] | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((sender_name, sender)) if sender_name else sender
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject.strip()
    msg["Message-ID"] = make_msgid(domain=sender.split("@", 1)[-1])
    msg["X-Unsent"] = "1"  # opens directly as an editable draft in Apple Mail / Thunderbird
    msg.set_content(body.strip() + "\n")
    for p in attachments:
        msg.add_attachment(p.read_bytes(), maintype="application", subtype="pdf", filename=p.name)
    return msg


def create_application_draft(
    to,
    subject: str,
    body: str,
    attachments=(),
    job_url: str | None = None,
    cc=(),
    dry_run: bool = False,
    force: bool = False,
    draft_dir: Path | None = None,
    ledger_path: Path | None = None,
) -> dict:
    """Validate and save one application email as a local draft (.eml + .json). Never sends."""
    recipients = _clean_addresses(to, "recipient", MAX_RECIPIENTS)
    if not recipients:
        raise EmailError("no recipient address given")
    copies = _clean_addresses(cc, "cc", MAX_RECIPIENTS)
    files = _check_attachments(attachments)
    if not subject or not subject.strip():
        raise EmailError("subject is empty")
    if len((body or "").strip()) < MIN_BODY_CHARS:
        raise EmailError(
            f"body is too short ({len((body or '').strip())} chars, minimum {MIN_BODY_CHARS}); "
            "nothing was saved. Write the full message (130-200 words) and run the command again"
        )

    previous = already_sent(job_url)
    if previous and not force:
        when = previous.get("drafted_at") or previous.get("sent_at") or "?"
        raise EmailError(
            f"an email draft/send for this job already exists ({when}) to "
            f"{', '.join(previous.get('to', []))}; not creating a duplicate"
        )

    sender, sender_name = sender_identity()
    msg = build_message(sender, sender_name, recipients, subject, body, files, copies)

    now = datetime.now(timezone.utc)
    tag = hashlib.sha1((job_url or f"{recipients[0]}:{subject}").encode("utf-8")).hexdigest()[:8]
    safe_subj = re.sub(r"[^\w\s-]", "", subject)[:40].strip().replace(" ", "_") or "application"
    stamp = now.strftime("%Y%m%d_%H%M%S")
    target_dir = Path(draft_dir) if draft_dir else DRAFT_DIR
    eml_path = target_dir / f"{stamp}_{safe_subj}_{tag}.eml"
    json_path = target_dir / f"{stamp}_{safe_subj}_{tag}.json"

    record = {
        "status": "draft",
        "drafted_at": now.isoformat(timespec="seconds"),
        "job_url": job_url,
        "to": recipients,
        "cc": copies,
        "subject": msg["Subject"],
        "body": body.strip(),
        "attachments": [p.name for p in files],
        "attachment_paths": [str(p.resolve()) for p in files],
        "message_id": msg["Message-ID"],
        "from": sender,
        "draft_path": str(eml_path),
        "meta_path": str(json_path),
    }
    if dry_run:
        record["dry_run"] = True
        return record

    target_dir.mkdir(parents=True, exist_ok=True)
    eml_path.write_bytes(msg.as_bytes())
    json_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    ledger = Path(ledger_path) if ledger_path else DRAFTS_LEDGER_PATH
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def send_application_email(to, subject: str, body: str, attachments=(), job_url: str | None = None,
                           cc=(), dry_run: bool = False, force: bool = False) -> dict:
    """Draft-only compatibility wrapper: saves a local draft and NEVER auto-sends via SMTP."""
    return create_application_draft(
        to=to,
        subject=subject,
        body=body,
        attachments=attachments,
        job_url=job_url,
        cc=cc,
        dry_run=dry_run,
        force=force,
    )
