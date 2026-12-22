"""Apply orchestration: acquire jobs, spawn Claude Code sessions, track results.

This is the main entry point for the apply pipeline. It pulls jobs from
the database, launches Chrome + Claude Code for each one, parses the
result, and updates the database. Supports parallel workers via --workers.
"""

import atexit
import json
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.live import Live

from applypilot import config, pause
from applypilot.database import get_connection
from applypilot.apply import chrome, dashboard, prompt as prompt_mod
from applypilot.apply.chrome import (
    launch_chrome, cleanup_worker, kill_all_chrome, detach_worker,
    reset_worker_dir, cleanup_on_exit, _kill_process_tree,
    BASE_CDP_PORT,
)
from applypilot.apply.dashboard import (
    init_worker, update_state, add_event, get_state,
    render_full, get_totals,
)

logger = logging.getLogger(__name__)

# Blocked sites loaded from config/sites.yaml
def _load_blocked():
    from applypilot.config import load_blocked_sites
    return load_blocked_sites()

# How often to poll the DB when the queue is empty (seconds)
POLL_INTERVAL = config.DEFAULTS["poll_interval"]

# Thread-safe shutdown coordination
_stop_event = threading.Event()

# Track active Claude Code processes for skip (Ctrl+C) handling
_claude_procs: dict[int, subprocess.Popen] = {}
_claude_lock = threading.Lock()

# Track workers whose Chrome window was intentionally kept open for user review
_detached_workers: set[int] = set()
_detached_lock = threading.Lock()

# Register cleanup on exit
atexit.register(cleanup_on_exit)
if platform.system() != "Windows":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))


# ---------------------------------------------------------------------------
# MCP config
# ---------------------------------------------------------------------------

GMAIL_KEYS_PATH = Path.home() / ".gmail-mcp" / "gcp-oauth.keys.json"


def gmail_available() -> bool:
    """True when the Gmail MCP server has OAuth keys to work with. Never for a client: the keys
    open the operator's own mailbox."""
    from applypilot.client import fixed_resume_mode
    return GMAIL_KEYS_PATH.exists() and not fixed_resume_mode()


def build_allowed_tools(include_gmail: bool = False,
                        include_applypilot: bool = True) -> list[str]:
    """Return the explicit Claude Code ``--allowedTools`` whitelist.

    Replaces ``--permission-mode bypassPermissions`` so the agent can only call
    Playwright MCP browser tools, applypilot's own cover-letter / send-email /
    ask-code subcommands, scoped email draft writing, and (when configured) read-only
    Gmail lookup tools. Arbitrary shell commands are forbidden.
    """
    tools: list[str] = ["mcp__playwright__*"]
    if include_applypilot:
        tools.extend([
            "Bash(applypilot cover-letter *)",
            "Bash(applypilot send-email *)",
            "Bash(applypilot ask-code *)",
            "Edit(./application_email.txt)",
            "Write(./application_email.txt)",
        ])
    if include_gmail:
        tools.extend([
            "mcp__gmail__search_emails",
            "mcp__gmail__read_email",
        ])
    return tools


DISALLOWED_TOOLS: tuple[str, ...] = (
    "NotebookEdit",
    "WebFetch",
    "WebSearch",
    "mcp__gmail__send_email",
    "mcp__gmail__draft_email",
    "mcp__gmail__modify_email",
    "mcp__gmail__delete_email",
    "mcp__gmail__download_attachment",
    "mcp__gmail__batch_modify_emails",
    "mcp__gmail__batch_delete_emails",
    "mcp__gmail__create_label",
    "mcp__gmail__update_label",
    "mcp__gmail__delete_label",
    "mcp__gmail__get_or_create_label",
    "mcp__gmail__list_email_labels",
    "mcp__gmail__create_filter",
    "mcp__gmail__list_filters",
    "mcp__gmail__get_filter",
    "mcp__gmail__delete_filter",
)


def _make_mcp_config(cdp_port: int) -> dict:
    """Build MCP config dict for a specific CDP port.

    The Gmail server is only included when its OAuth keys exist; otherwise it
    would fail to start on every run.
    """
    servers: dict = {
        "playwright": {
            "command": "npx",
            "args": [
                "@playwright/mcp@latest",
                f"--cdp-endpoint=http://localhost:{cdp_port}",
                f"--viewport-size={config.DEFAULTS['viewport']}",
            ],
        },
    }
    if gmail_available():
        servers["gmail"] = {
            "command": "npx",
            "args": ["-y", "@gongrzhe/server-gmail-autoauth-mcp"],
        }
    return {"mcpServers": servers}


# ---------------------------------------------------------------------------
# Database operations
# ---------------------------------------------------------------------------

def acquire_job(target_url: str | None = None, min_score: int = 7,
                worker_id: int = 0) -> dict | None:
    """Atomically acquire the next job to apply to.

    Args:
        target_url: Apply to a specific URL instead of picking from queue.
        min_score: Minimum fit_score threshold.
        worker_id: Worker claiming this job (for tracking).

    Returns:
        Job dict or None if the queue is empty.
    """
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")

        if target_url:
            like = f"%{target_url.split('?')[0].rstrip('/')}%"
            row = conn.execute("""
                SELECT url, title, site, application_url, tailored_resume_path,
                       fit_score, location, full_description, cover_letter_path
                FROM jobs
                WHERE (url = ? OR application_url = ? OR application_url LIKE ? OR url LIKE ?)
                  AND tailored_resume_path IS NOT NULL
                  -- a job never tried has a NULL status, which "!= 'in_progress'" would reject
                  AND (apply_status IS NULL OR apply_status NOT IN ('in_progress', 'applied'))
                ORDER BY (url = ?) DESC, (application_url = ?) DESC
                LIMIT 1
            """, (target_url, target_url, like, like, target_url, target_url)).fetchone()
        else:
            blocked_sites, blocked_patterns = _load_blocked()
            # Build parameterized filters to avoid SQL injection
            params: list = [min_score]
            site_clause = ""
            if blocked_sites:
                placeholders = ",".join("?" * len(blocked_sites))
                site_clause = f"AND site NOT IN ({placeholders})"
                params.extend(blocked_sites)
            url_clauses = ""
            if blocked_patterns:
                url_clauses = " ".join(f"AND url NOT LIKE ?" for _ in blocked_patterns)
                params.extend(blocked_patterns)
            rows = conn.execute(f"""
                SELECT url, title, site, application_url, tailored_resume_path,
                       fit_score, location, full_description, cover_letter_path, company
                FROM jobs
                WHERE tailored_resume_path IS NOT NULL
                  AND (apply_status IS NULL OR apply_status = 'failed')
                  AND (apply_attempts IS NULL OR apply_attempts < ?)
                  AND fit_score >= ?
                  {site_clause}
                  {url_clauses}
                  -- never work two postings with the same title at once: the second one
                  -- must see the first as applied so the duplicate check can catch it
                  AND NOT EXISTS (
                      SELECT 1 FROM jobs j2
                      WHERE j2.apply_status = 'in_progress'
                        AND lower(trim(j2.title)) = lower(trim(jobs.title))
                  )
                ORDER BY (priority_rank IS NULL), priority_rank, fit_score DESC, url
            """, [config.DEFAULTS["max_apply_attempts"]] + params).fetchall()
            # A copy of a role that already waits for the user's review is not filled in again
            from applypilot.apply.duplicates import split_held
            row, held = split_held(conn, rows)
            if held:
                logger.info("Held back (same role is waiting for review): %s",
                            "; ".join(f"{h['title']} @ {h['company']}" for h in held))
                if row is None:
                    add_event(f"[W{worker_id}] {len(held)} posting(s) held: same role waits for your review")

        if not row:
            conn.rollback()
            return None

        # Skip manual ATS sites (unsolvable CAPTCHAs)
        from applypilot.config import is_manual_ats
        apply_url = prompt_mod._apply_url(dict(row))
        if is_manual_ats(apply_url):
            conn.execute(
                "UPDATE jobs SET apply_status = 'manual', apply_error = 'manual ATS' WHERE url = ?",
                (row["url"],),
            )
            conn.commit()
            logger.info("Skipping manual ATS: %s", row["url"][:80])
            return None

        now = datetime.now(timezone.utc).isoformat()
        conn.execute("""
            UPDATE jobs SET apply_status = 'in_progress',
                           agent_id = ?,
                           last_attempted_at = ?
            WHERE url = ?
        """, (f"worker-{worker_id}", now, row["url"]))
        conn.commit()

        return dict(row)
    except Exception:
        conn.rollback()
        raise


def target_problem(target_url: str) -> str | None:
    """Why `--url` cannot be applied to, in words the user can act on; None when it can."""
    conn = get_connection()
    like = f"%{target_url.split('?')[0].rstrip('/')}%"
    rows = conn.execute(
        "SELECT url, apply_status, applied_at, tailored_resume_path, fit_score, score_reasoning FROM jobs "
        "WHERE url = ? OR application_url = ? OR application_url LIKE ? OR url LIKE ? "
        "ORDER BY (url = ?) DESC", (target_url, target_url, like, like, target_url)).fetchall()
    if not rows:
        return "This posting is not in the database. Add it first: applypilot add URL --stdin --score"
    if any(r["tailored_resume_path"] and r["apply_status"] not in ("in_progress", "applied") for r in rows):
        return None
    r = rows[0]
    if r["apply_status"] == "applied":
        return f"Already applied to on {str(r['applied_at'] or '')[:10] or 'an unknown date'}; not applying twice."
    if r["apply_status"] == "in_progress":
        return "This posting is being applied to right now."
    if str(r["score_reasoning"] or "").startswith("EXCLUDED"):
        return f"This posting is excluded. {r['score_reasoning']}"
    if r["fit_score"] is None:
        return "This posting is not scored yet. Run the score and tailor stages first."
    return (f"No resume is linked to this posting (score {r['fit_score']}). "
            f"Run the tailor stage with --min-score {r['fit_score']} or lower first.")


def mark_result(url: str, status: str, error: str | None = None,
                permanent: bool = False, duration_ms: int | None = None,
                task_id: str | None = None) -> None:
    """Update a job's apply status in the database."""
    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    if status == "applied":
        conn.execute("""
            UPDATE jobs SET apply_status = 'applied', applied_at = ?,
                           apply_error = NULL, agent_id = NULL,
                           apply_duration_ms = ?, apply_task_id = ?
            WHERE url = ?
        """, (now, duration_ms, task_id, url))
    else:
        attempts = 99 if permanent else "COALESCE(apply_attempts, 0) + 1"
        conn.execute(f"""
            UPDATE jobs SET apply_status = ?, apply_error = ?,
                           apply_attempts = {attempts}, agent_id = NULL,
                           apply_duration_ms = ?, apply_task_id = ?
            WHERE url = ?
        """, (status, error or "unknown", duration_ms, task_id, url))
    conn.commit()


def mark_review(url: str, screenshot_path: str | None = None,
                review_data: str | None = None, worker_id: int = 0,
                port: int | None = None, duration_ms: int | None = None) -> None:
    """Record a job paused before final Submit in review mode."""
    conn = get_connection()
    agent_tag = f"review-w{worker_id}-p{port}" if port is not None else f"review-w{worker_id}"
    conn.execute("""
        UPDATE jobs SET apply_status = 'ready_for_review',
                       apply_error = NULL,
                       agent_id = ?,
                       review_screenshot = ?,
                       review_data = ?,
                       apply_duration_ms = ?
        WHERE url = ?
    """, (agent_tag, screenshot_path, review_data, duration_ms, url))
    conn.commit()


def release_lock(url: str) -> None:
    """Release the in_progress lock without changing status."""
    conn = get_connection()
    conn.execute(
        "UPDATE jobs SET apply_status = NULL, agent_id = NULL WHERE url = ? AND apply_status = 'in_progress'",
        (url,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Utility modes (--gen, --mark-applied, --mark-failed, --reset-failed)
# ---------------------------------------------------------------------------

def gen_prompt(target_url: str, min_score: int = 7,
               model: str = "sonnet", worker_id: int = 0,
               review_mode: bool = True) -> Path | None:
    """Generate a prompt file and print the Claude CLI command for manual debugging.

    Returns:
        Path to the generated prompt file, or None if no job found.
    """
    job = acquire_job(target_url=target_url, min_score=min_score, worker_id=worker_id)
    if not job:
        return None

    # Read resume text
    resume_path = job.get("tailored_resume_path")
    txt_path = Path(resume_path).with_suffix(".txt") if resume_path else None
    resume_text = ""
    if txt_path and txt_path.exists():
        resume_text = txt_path.read_text(encoding="utf-8").replace("**", "")  # bold markers are for the PDF only

    prompt = prompt_mod.build_prompt(
        job=job,
        tailored_resume=resume_text,
        review_mode=review_mode,
    )

    # Release the lock so the job stays available
    release_lock(job["url"])

    # Write prompt file
    config.ensure_dirs()
    site_slug = (job.get("site") or "unknown")[:20].replace(" ", "_")
    prompt_file = config.LOG_DIR / f"prompt_{site_slug}_{job['title'][:30].replace(' ', '_')}.txt"
    prompt_file.write_text(prompt, encoding="utf-8")

    # Write MCP config for reference
    port = BASE_CDP_PORT + worker_id
    mcp_path = config.APP_DIR / f".mcp-apply-{worker_id}.json"
    mcp_path.write_text(json.dumps(_make_mcp_config(port)), encoding="utf-8")

    return prompt_file


def mark_job(url: str, status: str, reason: str | None = None) -> None:
    """Manually mark a job's apply status in the database.

    Args:
        url: Job URL to mark.
        status: One of 'applied', 'manual', 'skipped', or 'failed'.
        reason: Failure/note reason.
    """
    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    if status == "applied":
        conn.execute("""
            UPDATE jobs SET apply_status = 'applied', applied_at = ?,
                           apply_error = NULL, agent_id = NULL
            WHERE url = ?
        """, (now, url))
    elif status == "manual":
        conn.execute("""
            UPDATE jobs SET apply_status = 'manual',
                           apply_error = ?, agent_id = NULL
            WHERE url = ?
        """, (reason or "moved to manual", url))
    elif status == "skipped":
        conn.execute("""
            UPDATE jobs SET apply_status = 'failed',
                           apply_error = ?, apply_attempts = 99, agent_id = NULL
            WHERE url = ?
        """, (reason or "skipped by user", url))
    else:
        conn.execute("""
            UPDATE jobs SET apply_status = 'failed', apply_error = ?,
                           apply_attempts = 99, agent_id = NULL
            WHERE url = ?
        """, (reason or "manual", url))
    conn.commit()


def reset_failed() -> int:
    """Reset all failed jobs so they can be retried.

    Preserves applied, in_progress, ready_for_review, and manual jobs.

    Returns:
        Number of jobs reset.
    """
    conn = get_connection()
    cursor = conn.execute("""
        UPDATE jobs SET apply_status = NULL, apply_error = NULL,
                       apply_attempts = 0, agent_id = NULL
        WHERE apply_status = 'failed'
          OR (apply_status IS NOT NULL
              AND apply_status NOT IN ('applied', 'in_progress', 'ready_for_review', 'manual'))
    """)
    conn.commit()
    return cursor.rowcount


# ---------------------------------------------------------------------------
# Review artifacts (screenshot + filled summary)
# ---------------------------------------------------------------------------

def _extract_review_summary(output: str) -> str:
    """Extract structured summary between REVIEW_SUMMARY_BEGIN and REVIEW_SUMMARY_END."""
    m = re.search(r"REVIEW_SUMMARY_BEGIN\s*(.*?)\s*REVIEW_SUMMARY_END", output, re.S)
    if m:
        return m.group(1).strip()
    # Fallback: last non-empty lines of agent output (excluding raw result marker)
    lines = [
        ln.strip() for ln in output.splitlines()
        if ln.strip() and not ln.strip().startswith("RESULT:")
    ]
    return "\n".join(lines[-25:])[:4000]


def _capture_cdp_screenshot(port: int, dest_path: Path) -> bool:
    """Best-effort CDP screenshot fallback if the agent did not save one."""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            pages = [p for ctx in browser.contexts for p in ctx.pages]
            if not pages:
                return False
            page = pages[-1]
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(dest_path), full_page=True)
            return dest_path.exists()
    except Exception:
        return False


def _save_review_artifacts(job: dict, worker_id: int, port: int,
                           worker_dir: Path, output: str) -> tuple[str | None, str]:
    """Persist screenshot and filled-form summary into config.REVIEW_DIR."""
    config.ensure_dirs()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    site_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", (job.get("site") or "unknown"))[:24].strip("_") or "job"
    title_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", (job.get("title") or "role"))[:32].strip("_") or "role"
    stem = f"review_{ts}_w{worker_id}_{site_slug}_{title_slug}"

    screenshot_dest = config.REVIEW_DIR / f"{stem}.png"
    screenshot_saved = False

    # Prefer the screenshot captured by the agent in worker_dir
    preferred = worker_dir / "review_screenshot.png"
    candidates: list[Path] = []
    if preferred.exists():
        candidates.append(preferred)
    else:
        pngs = sorted(worker_dir.rglob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        candidates.extend(pngs)

    if candidates:
        try:
            shutil.copy2(str(candidates[0]), str(screenshot_dest))
            screenshot_saved = screenshot_dest.exists()
        except OSError:
            screenshot_saved = False

    if not screenshot_saved and port:
        screenshot_saved = _capture_cdp_screenshot(port, screenshot_dest)

    draft_match = re.search(r"EMAIL_DRAFT_SAVED\s+path=(\S+)", output)
    email_draft_path = draft_match.group(1) if draft_match else None

    summary = _extract_review_summary(output)
    payload = {
        "job_url": job.get("url", ""),
        "application_url": prompt_mod._apply_url(job),
        "title": job.get("title", ""),
        "company": job.get("site", ""),
        "worker_id": worker_id,
        "cdp_port": port,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "screenshot": str(screenshot_dest) if screenshot_saved else None,
        "email_draft_path": email_draft_path,
        "summary": summary,
        "resume_pdf": str(Path(job["tailored_resume_path"]).with_suffix(".pdf")) if job.get("tailored_resume_path") else None,
        "cover_letter_pdf": str(Path(job["cover_letter_path"]).with_suffix(".pdf")) if job.get("cover_letter_path") else None,
    }
    json_dest = config.REVIEW_DIR / f"{stem}.json"
    json_dest.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return (str(screenshot_dest) if screenshot_saved else None), json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Per-job execution
# ---------------------------------------------------------------------------

def run_job(job: dict, port: int, worker_id: int = 0,
            model: str = "sonnet", dry_run: bool = False,
            review_mode: bool = True,
            review_meta_out: dict | None = None) -> tuple[str, int]:
    """Spawn a Claude Code session for one job application.

    Returns:
        Tuple of (status_string, duration_ms). Status is one of:
        'ready_for_review', 'applied', 'expired', 'captcha', 'login_issue',
        'failed:reason', or 'skipped'.
    """
    # Read tailored resume text
    resume_path = job.get("tailored_resume_path")
    txt_path = Path(resume_path).with_suffix(".txt") if resume_path else None
    resume_text = ""
    if txt_path and txt_path.exists():
        resume_text = txt_path.read_text(encoding="utf-8").replace("**", "")  # bold markers are for the PDF only

    # Fresh working directory first: Playwright MCP only uploads files from the
    # agent's cwd, so the resume/cover letter PDFs are staged inside it.
    worker_dir = reset_worker_dir(worker_id)

    # Build the prompt
    agent_prompt = prompt_mod.build_prompt(
        job=job,
        tailored_resume=resume_text,
        dry_run=dry_run,
        dest_dir=worker_dir,
        review_mode=review_mode,
    )

    # Write per-worker MCP config
    mcp_config_path = config.APP_DIR / f".mcp-apply-{worker_id}.json"
    mcp_config_path.write_text(json.dumps(_make_mcp_config(port)), encoding="utf-8")

    allowed_tools = build_allowed_tools(include_gmail=gmail_available(), include_applypilot=True)

    # Build claude command (explicit --allowedTools whitelist; never bypassPermissions)
    cmd = [
        "claude",
        "--model", model,
        "-p",
        "--mcp-config", str(mcp_config_path),
        "--allowedTools", ",".join(allowed_tools),
        "--no-session-persistence",
        "--disallowedTools", ",".join(DISALLOWED_TOOLS),
        "--output-format", "stream-json",
        "--verbose", "-",
    ]

    env = os.environ.copy()
    env.pop("CLAUDECODE", None)
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)
    # Put the active Python venv's bin directory first so `applypilot ...` matches the whitelist
    venv_bin = str(Path(sys.executable).parent)
    env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"
    # `applypilot ask-code` waits for a person: longer than the CLI's default two minutes per command
    env["BASH_DEFAULT_TIMEOUT_MS"] = "300000"
    env["APPLYPILOT_WORKER"] = str(worker_id)
    from applypilot.apply import email_code
    email_code.clear(worker=str(worker_id))

    update_state(worker_id, status="applying", job_title=job["title"],
                 company=job.get("site", ""), score=job.get("fit_score", 0),
                 start_time=time.time(), actions=0, last_action="starting")
    add_event(f"[W{worker_id}] Starting: {job['title'][:40]} @ {job.get('site', '')}")

    worker_log = config.LOG_DIR / f"worker-{worker_id}.log"
    ts_header = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_header = (
        f"\n{'=' * 60}\n"
        f"[{ts_header}] {job['title']} @ {job.get('site', '')}\n"
        f"URL: {prompt_mod._apply_url(job)}\n"
        f"Score: {job.get('fit_score', 'N/A')}/10\n"
        f"{'=' * 60}\n"
    )

    start = time.time()
    stats: dict = {}
    proc = None

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=str(worker_dir),
        )
        with _claude_lock:
            _claude_procs[worker_id] = proc

        proc.stdin.write(agent_prompt)
        proc.stdin.close()

        text_parts: list[str] = []
        with open(worker_log, "a", encoding="utf-8") as lf:
            lf.write(log_header)

            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                    msg_type = msg.get("type")
                    if msg_type == "assistant":
                        for block in msg.get("message", {}).get("content", []):
                            bt = block.get("type")
                            if bt == "text":
                                text_parts.append(block["text"])
                                lf.write(block["text"] + "\n")
                            elif bt == "tool_use":
                                name = (
                                    block.get("name", "")
                                    .replace("mcp__playwright__", "")
                                    .replace("mcp__gmail__", "gmail:")
                                )
                                inp = block.get("input", {})
                                if "url" in inp:
                                    desc = f"{name} {inp['url'][:60]}"
                                elif "ref" in inp:
                                    desc = f"{name} {inp.get('element', inp.get('text', ''))}"[:50]
                                elif "fields" in inp:
                                    desc = f"{name} ({len(inp['fields'])} fields)"
                                elif "paths" in inp:
                                    desc = f"{name} upload"
                                elif name == "Bash" and "ask-code" in str(inp.get("command", "")):
                                    desc = "WAITING FOR THE EMAIL CODE"
                                    add_event(f"[W{worker_id}] [bold yellow]Email code needed.[/bold yellow] In another "
                                              f"terminal tab: {email_code.command_hint()}")
                                else:
                                    desc = name

                                lf.write(f"  >> {desc}\n")
                                ws = get_state(worker_id)
                                cur_actions = ws.actions if ws else 0
                                update_state(worker_id,
                                             actions=cur_actions + 1,
                                             last_action=desc[:35])
                    elif msg_type == "result":
                        stats = {
                            "input_tokens": msg.get("usage", {}).get("input_tokens", 0),
                            "output_tokens": msg.get("usage", {}).get("output_tokens", 0),
                            "cache_read": msg.get("usage", {}).get("cache_read_input_tokens", 0),
                            "cache_create": msg.get("usage", {}).get("cache_creation_input_tokens", 0),
                            "cost_usd": msg.get("total_cost_usd", 0),
                            "turns": msg.get("num_turns", 0),
                        }
                        text_parts.append(msg.get("result", ""))
                except json.JSONDecodeError:
                    text_parts.append(line)
                    lf.write(line + "\n")

        proc.wait(timeout=300)
        returncode = proc.returncode
        proc = None

        if returncode and returncode < 0:
            return "skipped", int((time.time() - start) * 1000)

        output = "\n".join(text_parts)
        elapsed = int(time.time() - start)
        duration_ms = int((time.time() - start) * 1000)

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        job_log = config.LOG_DIR / f"claude_{ts}_w{worker_id}_{job.get('site', 'unknown')[:20]}.txt"
        job_log.write_text(output, encoding="utf-8")

        if stats:
            try:  # persist Claude usage per application (logs/apply_usage.jsonl)
                with open(config.LOG_DIR / "apply_usage.jsonl", "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"),
                                         "job": job.get("title", "")[:80], "model": model,
                                         "seconds": elapsed, **stats}) + "\n")
            except Exception:
                pass
            cost = stats.get("cost_usd", 0)
            ws = get_state(worker_id)
            prev_cost = ws.total_cost if ws else 0.0
            update_state(worker_id, total_cost=prev_cost + cost)

        def _clean_reason(s: str) -> str:
            return re.sub(r'[*`"]+$', '', s).strip()

        if "RESULT:READY_FOR_REVIEW" in output:
            screenshot_path, review_data = _save_review_artifacts(
                job=job, worker_id=worker_id, port=port,
                worker_dir=worker_dir, output=output,
            )
            if review_meta_out is not None:
                review_meta_out["screenshot"] = screenshot_path
                review_meta_out["review_data"] = review_data
            add_event(f"[W{worker_id}] READY_FOR_REVIEW ({elapsed}s): {job['title'][:30]}")
            update_state(worker_id, status="review",
                         last_action=f"READY_FOR_REVIEW ({elapsed}s)")
            return "ready_for_review", duration_ms

        for result_status in ["APPLIED", "EXPIRED", "CAPTCHA", "LOGIN_ISSUE"]:
            if f"RESULT:{result_status}" in output:
                add_event(f"[W{worker_id}] {result_status} ({elapsed}s): {job['title'][:30]}")
                update_state(worker_id, status=result_status.lower(),
                             last_action=f"{result_status} ({elapsed}s)")
                return result_status.lower(), duration_ms

        if "RESULT:FAILED" in output:
            for out_line in output.split("\n"):
                if "RESULT:FAILED" in out_line:
                    reason = (
                        out_line.split("RESULT:FAILED:")[-1].strip()
                        if ":" in out_line[out_line.index("FAILED") + 6:]
                        else "unknown"
                    )
                    reason = _clean_reason(reason)
                    PROMOTE_TO_STATUS = {"captcha", "expired", "login_issue"}
                    if reason in PROMOTE_TO_STATUS:
                        add_event(f"[W{worker_id}] {reason.upper()} ({elapsed}s): {job['title'][:30]}")
                        update_state(worker_id, status=reason,
                                     last_action=f"{reason.upper()} ({elapsed}s)")
                        return reason, duration_ms
                    add_event(f"[W{worker_id}] FAILED ({elapsed}s): {reason[:30]}")
                    update_state(worker_id, status="failed",
                                 last_action=f"FAILED: {reason[:25]}")
                    return f"failed:{reason}", duration_ms
            return "failed:unknown", duration_ms

        # Claude CLI refused to run (usage limit, rate limit, overload, auth): this is not
        # the job's fault. Pause the worker instead of burning the job's attempts.
        low = output.lower()
        if any(p in low for p in _CLI_PAUSE_MARKERS):
            add_event(f"[W{worker_id}] CLI UNAVAILABLE (usage/rate limit) -- pausing")
            update_state(worker_id, status="paused", last_action="claude limit, pausing")
            return "paused:usage_limit", duration_ms

        add_event(f"[W{worker_id}] NO RESULT ({elapsed}s)")
        update_state(worker_id, status="failed", last_action=f"no result ({elapsed}s)")
        return "failed:no_result_line", duration_ms

    except subprocess.TimeoutExpired:
        duration_ms = int((time.time() - start) * 1000)
        elapsed = int(time.time() - start)
        add_event(f"[W{worker_id}] TIMEOUT ({elapsed}s)")
        update_state(worker_id, status="failed", last_action=f"TIMEOUT ({elapsed}s)")
        return "failed:timeout", duration_ms
    except Exception as e:
        duration_ms = int((time.time() - start) * 1000)
        add_event(f"[W{worker_id}] ERROR: {str(e)[:40]}")
        update_state(worker_id, status="failed", last_action=f"ERROR: {str(e)[:25]}")
        return f"failed:{str(e)[:100]}", duration_ms
    finally:
        email_code.clear(worker=str(worker_id))
        with _claude_lock:
            _claude_procs.pop(worker_id, None)
        if proc is not None and proc.poll() is None:
            _kill_process_tree(proc.pid)


# ---------------------------------------------------------------------------
# Permanent failure classification
# ---------------------------------------------------------------------------

PERMANENT_FAILURES: set[str] = {
    "expired", "captcha", "login_issue",
    "not_eligible_location", "not_eligible_salary",
    "already_applied", "account_required",
    "not_a_job_application", "unsafe_permissions",
    "unsafe_verification", "sso_required",
    "site_blocked", "cloudflare_blocked", "blocked_by_cloudflare",
}

# Output fragments that mean the Claude CLI itself could not work (not a job failure)
_CLI_PAUSE_MARKERS: tuple[str, ...] = (
    "hit your 5-hour limit", "usage limit", "rate limit", "limit · resets", "limit - resets",
    "resets at", "overloaded", "credit balance", "please try again later", "not logged in",
    "invalid api key", "authentication_error", "429",
)
PAUSE_ON_CLI_LIMIT_SECONDS = 900

PERMANENT_PREFIXES: tuple[str, ...] = (
    "site_blocked", "cloudflare", "blocked_by", "email_only", "no_job_url", "not_a_job_application",
    "unsafe_", "duplicate_application",
    # The posting itself rules the candidate out (location, work authorization, salary): retrying cannot change it.
    "not_eligible_",
)


def _is_permanent_failure(result: str) -> bool:
    """Determine if a failure should never be retried."""
    reason = result.split(":", 1)[-1] if ":" in result else result
    return (
        result in PERMANENT_FAILURES
        or reason in PERMANENT_FAILURES
        or any(reason.startswith(p) for p in PERMANENT_PREFIXES)
    )


# ---------------------------------------------------------------------------
# Worker loop
# ---------------------------------------------------------------------------

def _wait_for_review_decision(url: str, worker_id: int, poll_s: float = 2.0) -> str | None:
    """Wait until the user acts on a ready_for_review job in the web console.

    Returns the new apply_status once changed, or None if stopped early.
    """
    add_event(f"[W{worker_id}] Waiting for user review decision in web console...")
    update_state(worker_id, status="review", last_action="waiting for review click")
    while not _stop_event.is_set():
        conn = get_connection()
        row = conn.execute("SELECT apply_status FROM jobs WHERE url = ?", (url,)).fetchone()
        if not row or row["apply_status"] != "ready_for_review":
            return row["apply_status"] if row else None
        if _stop_event.wait(timeout=poll_s):
            return None
    return None


def worker_loop(worker_id: int = 0, limit: int = 1,
                target_url: str | None = None,
                min_score: int = 7, headless: bool | None = None,
                model: str = "sonnet", dry_run: bool = False,
                continuous: bool = False,
                review_mode: bool = True) -> tuple[int, int]:
    """Run jobs sequentially until limit is reached or queue is empty.

    headless=None means: read HEADLESS from run_settings.env before every browser launch
    (forced visible when review_mode=True so the user can inspect and submit).

    Args:
        worker_id: Numeric worker identifier.
        limit: Max jobs to process (0 = no cap: every pending job, then stop when the queue is empty).
        target_url: Apply to a specific URL.
        min_score: Minimum fit_score threshold.
        headless: Run Chrome headless.
        model: Claude model name.
        dry_run: Don't click Submit.
        continuous: Keep polling for new jobs forever instead of stopping on an empty queue.
        review_mode: Stop before final Submit and keep Chrome open for manual review (default True).

    Returns:
        Tuple of (applied_or_reviewed_count, failed_count).
    """
    applied = 0
    failed = 0
    unlimited = limit <= 0   # local patch 2026-11-03: 0 = no cap; "forever" is the explicit flag now
    jobs_done = 0
    empty_polls = 0
    port = BASE_CDP_PORT + worker_id

    while not _stop_event.is_set():
        if not continuous and not unlimited and jobs_done >= limit:
            break

        def _paused() -> None:   # Pause pressed: the job in hand finished, nothing new until Resume
            add_event(f"[W{worker_id}] Paused: waiting for Resume")
            update_state(worker_id, status="paused", job_title="", company="",
                         last_action="paused, waiting for Resume", actions=0)
        if pause.wait_if_paused("apply", stop_event=_stop_event, on_pause=_paused,
                                on_resume=lambda: add_event(f"[W{worker_id}] Resumed")) and _stop_event.is_set():
            break

        update_state(worker_id, status="idle", job_title="", company="",
                     last_action="waiting for job", actions=0)

        job = acquire_job(target_url=target_url, min_score=min_score,
                          worker_id=worker_id)
        if not job:
            if not continuous:
                add_event(f"[W{worker_id}] Queue empty")
                update_state(worker_id, status="done", last_action="queue empty")
                break
            empty_polls += 1
            update_state(worker_id, status="idle",
                         last_action=f"polling ({empty_polls})")
            if empty_polls == 1:
                add_event(f"[W{worker_id}] Queue empty, polling every {POLL_INTERVAL}s...")
            # Use Event.wait for interruptible sleep
            if _stop_event.wait(timeout=POLL_INTERVAL):
                break  # Stop was requested during wait
            continue

        empty_polls = 0

        chrome_proc = None
        keep_chrome = False
        stop_after_job = False
        try:
            add_event(f"[W{worker_id}] Launching Chrome...")
            if headless is not None:
                hl = headless
            elif review_mode and not dry_run:
                # Review mode needs a visible Chrome window for the candidate
                hl = False
            else:
                hl = config.headless_setting()
            chrome_proc = launch_chrome(worker_id, port=port, headless=hl)

            review_meta: dict = {}
            result, duration_ms = run_job(
                job, port=port, worker_id=worker_id,
                model=model, dry_run=dry_run,
                review_mode=review_mode,
                review_meta_out=review_meta,
            )

            if result == "skipped":
                release_lock(job["url"])
                add_event(f"[W{worker_id}] Skipped: {job['title'][:30]}")
                continue
            elif result.startswith("paused:"):
                # Job goes back to the queue untouched; wait for the limit window to pass.
                release_lock(job["url"])
                add_event(f"[W{worker_id}] Paused {PAUSE_ON_CLI_LIMIT_SECONDS // 60} min (Claude unavailable)")
                if _stop_event.wait(timeout=PAUSE_ON_CLI_LIMIT_SECONDS):
                    break
                continue
            elif result == "ready_for_review":
                if dry_run:
                    release_lock(job["url"])
                    add_event(f"[W{worker_id}] DRY RUN READY_FOR_REVIEW: {job['title'][:30]}")
                else:
                    mark_review(
                        job["url"],
                        screenshot_path=review_meta.get("screenshot"),
                        review_data=review_meta.get("review_data"),
                        worker_id=worker_id,
                        port=port,
                        duration_ms=duration_ms,
                    )
                    detach_worker(worker_id)
                    with _detached_lock:
                        _detached_workers.add(worker_id)
                    keep_chrome = True
                    add_event(
                        f"[W{worker_id}] Paused before Submit (Chrome open on :{port}): {job['title'][:30]}"
                    )
                applied += 1
                update_state(worker_id, jobs_applied=applied,
                             jobs_done=applied + failed)

                # If this worker has more jobs to run, wait for the user's decision in the web console
                more_jobs = not dry_run and not target_url and (continuous or unlimited or (jobs_done + 1) < limit)
                if more_jobs:
                    decision = _wait_for_review_decision(job["url"], worker_id)
                    if decision in ("applied", "failed"):
                        # User marked submitted or skipped -> safe to close this Chrome and move on
                        keep_chrome = False
                        with _detached_lock:
                            _detached_workers.discard(worker_id)
                    else:
                        # User moved to manual or stopped -> leave Chrome untouched and stop worker
                        stop_after_job = True
            elif result == "applied":
                if dry_run:
                    # Nothing was submitted: leave the job in the queue for a real run.
                    release_lock(job["url"])
                    add_event(f"[W{worker_id}] DRY RUN OK, not submitted: {job['title'][:30]}")
                else:
                    mark_result(job["url"], "applied", duration_ms=duration_ms)
                applied += 1
                update_state(worker_id, jobs_applied=applied,
                             jobs_done=applied + failed)
            elif "not_on_company_site" in result or "recruiter_account_required" in result:
                why = ("not_on_company_site: only on a job board that needs an account; apply by hand"
                       if "not_on_company_site" in result else
                       "recruiter_account_required: the recruitment agency needs a candidate account; apply by hand")
                mark_result(job["url"], "manual", why, duration_ms=duration_ms)
                failed += 1
                update_state(worker_id, jobs_failed=failed, jobs_done=applied + failed)
            else:
                reason = result.split(":", 1)[-1] if ":" in result else result
                mark_result(job["url"], "failed", reason,
                            permanent=_is_permanent_failure(result),
                            duration_ms=duration_ms)
                failed += 1
                update_state(worker_id, jobs_failed=failed,
                             jobs_done=applied + failed)

        except KeyboardInterrupt:
            release_lock(job["url"])
            if _stop_event.is_set():
                break
            add_event(f"[W{worker_id}] Job skipped (Ctrl+C)")
            continue
        except Exception as e:
            logger.exception("Worker %d launcher error", worker_id)
            add_event(f"[W{worker_id}] Launcher error: {str(e)[:40]}")
            release_lock(job["url"])
            failed += 1
            update_state(worker_id, jobs_failed=failed)
        finally:
            if chrome_proc and not keep_chrome:
                cleanup_worker(worker_id, chrome_proc)

        jobs_done += 1
        if target_url or stop_after_job:
            break

    update_state(worker_id, status="done", last_action="finished")
    return applied, failed


# ---------------------------------------------------------------------------
# Main entry point (called from cli.py)
# ---------------------------------------------------------------------------

def main(limit: int = 1, target_url: str | None = None,
         min_score: int = 7, headless: bool | None = None, model: str = "sonnet",
         dry_run: bool = False, continuous: bool = False,
         poll_interval: int = 60, workers: int = 1,
         review_mode: bool = True) -> None:
    """Launch the apply pipeline.

    Args:
        limit: Max jobs to apply to (0 = no cap: all pending jobs, then stop).
        target_url: Apply to a specific URL.
        min_score: Minimum fit_score threshold.
        headless: Run Chrome in headless mode.
        model: Claude model name.
        dry_run: Don't click Submit.
        continuous: Run forever, polling for new jobs.
        poll_interval: Seconds between DB polls when queue is empty.
        workers: Number of parallel workers (default 1).
        review_mode: Pause before final Submit and keep Chrome open (default True).
    """
    global POLL_INTERVAL
    POLL_INTERVAL = poll_interval
    _stop_event.clear()
    with _detached_lock:
        _detached_workers.clear()

    config.ensure_dirs()
    try:
        from applypilot.client import compute_priority
        compute_priority()
    except Exception as e:
        logger.error("Client priority failed: %s", e)
    console = Console()

    if target_url:
        problem = target_problem(target_url)
        if problem:
            console.print(f"[yellow]{problem}[/yellow]")
            return

    effective_limit = 0 if continuous else limit
    mode_label = "continuous" if continuous else ("all pending jobs" if limit <= 0 else f"{limit} jobs")
    submit_label = "dry-run" if dry_run else ("review mode (manual submit)" if review_mode else "auto-submit")

    # Initialize dashboard for all workers
    for i in range(workers):
        init_worker(i)

    worker_label = f"{workers} worker{'s' if workers > 1 else ''}"
    console.print(
        f"Launching apply pipeline ({mode_label}, {submit_label}, {worker_label}, poll every {POLL_INTERVAL}s)..."
    )
    console.print("[dim]Ctrl+C = skip current job(s) | Ctrl+C x2 = stop[/dim]")

    # Double Ctrl+C handler
    _ctrl_c_count = 0

    def _sigint_handler(sig, frame):
        nonlocal _ctrl_c_count
        _ctrl_c_count += 1
        if _ctrl_c_count == 1:
            console.print("\n[yellow]Skipping current job(s)... (Ctrl+C again to STOP)[/yellow]")
            # Kill all active Claude processes to skip current jobs
            with _claude_lock:
                for wid, cproc in list(_claude_procs.items()):
                    if cproc.poll() is None:
                        _kill_process_tree(cproc.pid)
        else:
            console.print("\n[red bold]STOPPING[/red bold]")
            _stop_event.set()
            with _claude_lock:
                for wid, cproc in list(_claude_procs.items()):
                    if cproc.poll() is None:
                        _kill_process_tree(cproc.pid)
            with _detached_lock:
                has_detached = bool(_detached_workers)
            kill_all_chrome(sweep_base_port=not has_detached)
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _sigint_handler)

    try:
        with Live(render_full(), console=console, refresh_per_second=2) as live:
            # Daemon thread for display refresh only (no business logic)
            _dashboard_running = True

            def _refresh():
                while _dashboard_running:
                    live.update(render_full())
                    time.sleep(0.5)

            refresh_thread = threading.Thread(target=_refresh, daemon=True)
            refresh_thread.start()

            if workers == 1:
                # Single worker — run directly in main thread
                total_applied, total_failed = worker_loop(
                    worker_id=0,
                    limit=effective_limit,
                    target_url=target_url,
                    min_score=min_score,
                    headless=headless,
                    model=model,
                    dry_run=dry_run,
                    continuous=continuous,
                    review_mode=review_mode,
                )
            else:
                # Multi-worker — distribute limit across workers
                if effective_limit:
                    base = effective_limit // workers
                    extra = effective_limit % workers
                    limits = [base + (1 if i < extra else 0)
                              for i in range(workers)]
                else:
                    limits = [0] * workers  # no cap (continuous, or all pending jobs)

                with ThreadPoolExecutor(max_workers=workers,
                                        thread_name_prefix="apply-worker") as executor:
                    futures = {
                        executor.submit(
                            worker_loop,
                            worker_id=i,
                            limit=limits[i],
                            target_url=target_url,
                            min_score=min_score,
                            headless=headless,
                            model=model,
                            dry_run=dry_run,
                            continuous=continuous,
                            review_mode=review_mode,
                        ): i
                        for i in range(workers)
                    }

                    results: list[tuple[int, int]] = []
                    for future in as_completed(futures):
                        wid = futures[future]
                        try:
                            results.append(future.result())
                        except Exception:
                            logger.exception("Worker %d crashed", wid)
                            results.append((0, 0))

                total_applied = sum(r[0] for r in results)
                total_failed = sum(r[1] for r in results)

            _dashboard_running = False
            refresh_thread.join(timeout=2)
            live.update(render_full())

        totals = get_totals()
        done_label = "ready for review" if (review_mode and not dry_run) else "applied"
        console.print(
            f"\n[bold]Done: {total_applied} {done_label}, {total_failed} failed "
            f"(${totals['cost']:.3f})[/bold]"
        )
        with _detached_lock:
            has_detached = bool(_detached_workers)
        if has_detached:
            console.print(
                "[cyan]Review Chrome window(s) left open. Open the web console "
                "(applypilot web) to inspect screenshots and mark Submitted / Skip / Manual.[/cyan]"
            )
        console.print(f"Logs: {config.LOG_DIR}")

    except KeyboardInterrupt:
        pass
    finally:
        _stop_event.set()
        with _detached_lock:
            has_detached = bool(_detached_workers)
        kill_all_chrome(sweep_base_port=not has_detached)
