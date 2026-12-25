"""ApplyPilot CLI — the main entry point."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from applypilot import __version__

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)

app = typer.Typer(
    name="applypilot",
    help="AI-powered end-to-end job application pipeline.",
    no_args_is_help=True,
)
console = Console()
log = logging.getLogger(__name__)

# Valid pipeline stages (in execution order)
VALID_STAGES = ("discover", "enrich", "score", "tailor", "cover", "pdf")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _bootstrap() -> None:
    """Common setup: load env, create dirs, init DB."""
    from applypilot.config import load_env, ensure_dirs
    from applypilot.database import init_db

    load_env()
    ensure_dirs()
    init_db()


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"[bold]applypilot[/bold] {__version__}")
        raise typer.Exit()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", "-V",
        help="Show version and exit.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """ApplyPilot — AI-powered end-to-end job application pipeline."""


@app.command()
def init() -> None:
    """Run the first-time setup wizard (profile, resume, search config)."""
    from applypilot.wizard.init import run_wizard

    run_wizard()


@app.command()
def run(
    stages: Optional[list[str]] = typer.Argument(
        None,
        help=(
            "Pipeline stages to run. "
            f"Valid: {', '.join(VALID_STAGES)}, all. "
            "Defaults to 'all' if omitted."
        ),
    ),
    min_score: int = typer.Option(7, "--min-score", help="Minimum fit score for tailor/cover stages."),
    workers: int = typer.Option(1, "--workers", "-w", help="Parallel threads for discovery/enrichment stages."),
    stream: bool = typer.Option(False, "--stream", help="Run stages concurrently (streaming mode)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview stages without executing."),
    only: Optional[list[str]] = typer.Option(
        None,
        "--only",
        help="Limit discover stage to specific sources (comma-separated or repeatable): jobspy, francetravail, apec, alerts, workday, smartextract.",
    ),
    validation: str = typer.Option(
        "normal",
        "--validation",
        help=(
            "Validation strictness for tailor/cover stages. "
            "strict: banned words = errors, judge must pass. "
            "normal: banned words = warnings only (default, recommended for Gemini free tier). "
            "lenient: banned words ignored, LLM judge skipped (fastest, fewest API calls)."
        ),
    ),
) -> None:
    """Run pipeline stages: discover, enrich, score, tailor, cover, pdf."""
    _bootstrap()

    from applypilot.pipeline import parse_discover_only, run_pipeline

    stage_list = stages if stages else ["all"]

    # Validate --only before running
    try:
        discover_only = parse_discover_only(only)
    except ValueError as exc:
        console.print(f"[red]Invalid --only value:[/red] {exc}")
        raise typer.Exit(code=1)

    # Validate stage names
    for s in stage_list:
        if s != "all" and s not in VALID_STAGES:
            console.print(
                f"[red]Unknown stage:[/red] '{s}'. "
                f"Valid stages: {', '.join(VALID_STAGES)}, all"
            )
            raise typer.Exit(code=1)

    # Gate AI stages behind Tier 2
    llm_stages = {"score", "tailor", "cover"}
    if any(s in stage_list for s in llm_stages) or "all" in stage_list:
        from applypilot.config import check_tier
        check_tier(2, "AI scoring/tailoring")

    # Validate the --validation flag value
    valid_modes = ("strict", "normal", "lenient")
    if validation not in valid_modes:
        console.print(
            f"[red]Invalid --validation value:[/red] '{validation}'. "
            f"Choose from: {', '.join(valid_modes)}"
        )
        raise typer.Exit(code=1)

    result = run_pipeline(
        stages=stage_list,
        min_score=min_score,
        dry_run=dry_run,
        stream=stream,
        workers=workers,
        validation_mode=validation,
        discover_only=discover_only,
    )

    if result.get("errors"):
        raise typer.Exit(code=1)


@app.command()
def apply(
    limit: Optional[int] = typer.Option(None, "--limit", "-l", help="Max applications to submit."),
    workers: int = typer.Option(1, "--workers", "-w", help="Number of parallel browser workers."),
    min_score: int = typer.Option(7, "--min-score", help="Minimum fit score for job selection."),
    model: Optional[str] = typer.Option(None, "--model", "-m", help="Claude model name. Default: APPLY_MODEL in run_settings.env, else sonnet."),
    continuous: bool = typer.Option(False, "--continuous", "-c", help="Run forever, polling for new jobs."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview actions without submitting."),
    auto_submit: bool = typer.Option(False, "--auto-submit", help="Disable review mode and allow automatic final submission (default: review mode ON)."),
    headless: Optional[bool] = typer.Option(None, "--headless/--no-headless", help="Browser without a window. Default: visible in review mode, else HEADLESS in run_settings.env."),
    url: Optional[str] = typer.Option(None, "--url", help="Apply to a specific job URL."),
    gen: bool = typer.Option(False, "--gen", help="Generate prompt file for manual debugging instead of running."),
    mark_applied: Optional[str] = typer.Option(None, "--mark-applied", help="Manually mark a job URL as applied."),
    mark_failed: Optional[str] = typer.Option(None, "--mark-failed", help="Manually mark a job URL as failed (provide URL)."),
    fail_reason: Optional[str] = typer.Option(None, "--fail-reason", help="Reason for --mark-failed."),
    reset_failed: bool = typer.Option(False, "--reset-failed", help="Reset all failed jobs for retry."),
) -> None:
    """Launch apply pipeline (review mode ON by default: pauses before Submit)."""
    _bootstrap()

    from applypilot.config import check_tier, PROFILE_PATH as _profile_path, apply_model_setting
    from applypilot.database import get_connection

    effective_model = model or apply_model_setting()

    # --- Utility modes (no Chrome/Claude needed) ---

    if mark_applied:
        from applypilot.apply.launcher import mark_job
        mark_job(mark_applied, "applied")
        console.print(f"[green]Marked as applied:[/green] {mark_applied}")
        return

    if mark_failed:
        from applypilot.apply.launcher import mark_job
        mark_job(mark_failed, "failed", reason=fail_reason)
        console.print(f"[yellow]Marked as failed:[/yellow] {mark_failed} ({fail_reason or 'manual'})")
        return

    if reset_failed:
        from applypilot.apply.launcher import reset_failed as do_reset
        count = do_reset()
        console.print(f"[green]Reset {count} failed job(s) for retry.[/green]")
        return

    # --- Full apply mode ---

    # Check 1: Tier 3 required (Claude Code CLI + Chrome)
    check_tier(3, "auto-apply")

    # Check 2: Profile exists
    if not _profile_path.exists():
        console.print(
            "[red]Profile not found.[/red]\n"
            "Run [bold]applypilot init[/bold] to create your profile first."
        )
        raise typer.Exit(code=1)

    from applypilot.client import fixed_resume_mode
    if fixed_resume_mode():
        from applypilot.client_setup import ensure_account_password
        if ensure_account_password(_profile_path.parent):
            console.print("A password was set for this client's accounts on career sites. It is on the Profile page "
                          "('Password for job-site accounts'); pass it on to the client.")

    # Check 3: Tailored resumes exist (skip for --gen with --url)
    if not (gen and url):
        conn = get_connection()
        ready = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE tailored_resume_path IS NOT NULL AND applied_at IS NULL"
        ).fetchone()[0]
        if ready == 0:
            console.print(
                "[red]No tailored resumes ready.[/red]\n"
                "Run [bold]applypilot run score tailor[/bold] first to prepare applications."
            )
            raise typer.Exit(code=1)

    review_mode = not auto_submit

    if gen:
        from applypilot.apply.launcher import (
            gen_prompt,
            build_allowed_tools,
            gmail_available,
        )
        target = url or ""
        if not target:
            console.print("[red]--gen requires --url to specify which job.[/red]")
            raise typer.Exit(code=1)
        prompt_file = gen_prompt(
            target, min_score=min_score, model=effective_model, review_mode=review_mode
        )
        if not prompt_file:
            console.print("[red]No matching job found for that URL.[/red]")
            raise typer.Exit(code=1)
        mcp_path = _profile_path.parent / ".mcp-apply-0.json"
        allowed = ",".join(build_allowed_tools(include_gmail=gmail_available(), include_applypilot=True))
        console.print(f"[green]Wrote prompt to:[/green] {prompt_file}")
        console.print(f"\n[bold]Run manually:[/bold]")
        console.print(
            f"  claude --model {effective_model} -p "
            f"--mcp-config {mcp_path} "
            f'--allowedTools "{allowed}" < {prompt_file}'
        )
        return

    from applypilot.apply.launcher import main as apply_main

    effective_limit = limit if limit is not None else (0 if continuous else 1)

    console.print("\n[bold blue]Launching Apply Pipeline[/bold blue]")
    console.print(f"  Mode:     {'review (stop before Submit)' if review_mode else 'auto-submit'}")
    console.print(f"  Limit:    {'unlimited' if continuous else effective_limit}")
    console.print(f"  Workers:  {workers}")
    console.print(f"  Model:    {effective_model}")
    console.print(f"  Headless: {'visible (review mode)' if (headless is None and review_mode and not dry_run) else ('from run_settings.env (live)' if headless is None else headless)}")
    console.print(f"  Dry run:  {dry_run}")
    if url:
        console.print(f"  Target:   {url}")
    console.print()

    apply_main(
        limit=effective_limit,
        target_url=url,
        min_score=min_score,
        headless=headless,
        model=effective_model,
        dry_run=dry_run,
        continuous=continuous,
        workers=workers,
        review_mode=review_mode,
    )


@app.command()
def inbox(
    days: int = typer.Option(3, "--days", "-d", help="How many days of mail to scan."),
    watch: bool = typer.Option(False, "--watch", help="Keep running and re-check every --interval minutes."),
    interval: int = typer.Option(10, "--interval", help="Minutes between checks in --watch mode."),
    no_label: bool = typer.Option(False, "--no-label", help="Do not add ApplyPilot/* labels in Gmail."),
    no_notify: bool = typer.Option(False, "--no-notify", help="Do not show macOS notifications."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Classify and print only: no labels, notifications or saving."),
    show: bool = typer.Option(False, "--show", help="Print all stored responses and exit (no Gmail access)."),
    no_alerts: bool = typer.Option(False, "--no-alerts", help="Do not turn job-alert emails (HelloWork) into postings."),
) -> None:
    """Read Gmail, find replies from companies, label them and notify you."""
    _bootstrap()
    import time
    from rich.table import Table
    from applypilot.inbox import check_inbox, write_digest, CATEGORIES
    from applypilot.discovery.alerts import ingest_alerts

    if show:
        path = write_digest()
        console.print(open(path, encoding="utf-8").read())
        return

    def once() -> bool:
        try:
            new = check_inbox(days=days, label=not no_label, notify_user=not no_notify, dry_run=dry_run)
        except Exception as exc:
            console.print(f"[red]Inbox check failed:[/red] {exc}")
            return False
        stamp = time.strftime("%H:%M")
        if not new:
            console.print(f"[dim]{stamp} no new job emails[/dim]")
            return True
        t = Table(title=f"{stamp} new job emails")
        for col in ("Category", "Company", "Summary", "To do"):
            t.add_column(col, overflow="fold")
        for r in new:
            t.add_row(CATEGORIES.get(r["category"], (r["category"],))[0] or r["category"],
                      r["company"] or r["sender"][:30], r["summary"], r["action"] or "")
        console.print(t)
        if not dry_run:
            console.print("[dim]All responses: ~/ApplyPilot/responses.md[/dim]")
        return True

    def alerts_once() -> None:
        if no_alerts:
            return
        try:
            a = ingest_alerts(days=max(days, 3), dry_run=dry_run)
        except Exception as exc:
            console.print(f"[red]Job-alert emails failed:[/red] {exc}")
            return
        if a["emails"]:
            console.print(f"[dim]Job alerts: {a['emails']} emails, {a['new']} new postings, "
                          f"{a['existing']} already known, {a['filtered']} outside your locations[/dim]")

    ok = once()
    alerts_once()
    while watch:
        time.sleep(max(1, interval) * 60)
        once()
        alerts_once()
    if not ok:
        raise typer.Exit(code=1)   # a failed check must not show as "Done" in the UI


@app.command()
def pause(target: str = typer.Argument("all", help="discover | pipeline | apply | followups | round | all")) -> None:
    """Pause a stage: the job in hand finishes, then the run waits where it is until `resume`."""
    from applypilot import pause as gate
    try:
        groups = gate.pause(target)
    except ValueError as exc:
        raise typer.BadParameter(str(exc))
    console.print("Paused: " + ", ".join(gate.LABELS[g] for g in groups) + f"  (applypilot resume {target} to continue)")


@app.command()
def resume(target: str = typer.Argument("all", help="discover | pipeline | apply | followups | round | all")) -> None:
    """Resume paused stages; runs waiting at the gate continue where they stopped."""
    from applypilot import pause as gate
    try:
        groups = gate.resume(target)
    except ValueError as exc:
        raise typer.BadParameter(str(exc))
    console.print("Resumed: " + ", ".join(gate.LABELS[g] for g in groups))


@app.command()
def alerts(
    days: int = typer.Option(7, "--days", "-d", help="How many days of alert emails to read."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be added without saving."),
) -> None:
    """Turn job-alert emails in Gmail (HelloWork) into postings for the pipeline."""
    _bootstrap()
    from applypilot.discovery.alerts import ingest_alerts
    a = ingest_alerts(days=days, dry_run=dry_run)
    console.print(f"Job alerts: {a['emails']} emails read, {a['links']} links, [bold]{a['new']} new postings[/bold], "
                  f"{a['existing']} already known, {a['filtered']} outside your locations, {a['errors']} errors"
                  + (" (dry run, nothing saved)" if dry_run else ""))


@app.command()
def ui(
    host: str = typer.Option("127.0.0.1", "--host", help="Interface to bind. Use 0.0.0.0 only with APPLYPILOT_UI_PASSWORD set."),
    port: int = typer.Option(8765, "--port", "-p", help="Port."),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the browser."),
) -> None:
    """Start the web UI: dashboard, runs, scheduler and settings."""
    _bootstrap()
    import os
    import webbrowser
    if host not in ("127.0.0.1", "localhost") and not os.environ.get("APPLYPILOT_UI_PASSWORD"):
        console.print("[red]Refusing to listen on a public interface without APPLYPILOT_UI_PASSWORD.[/red]")
        raise typer.Exit(code=1)
    from applypilot.web.server import serve
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '127.0.0.1') else host}:{port}"
    console.print(f"[bold]ApplyPilot UI[/bold] on {url}  (Ctrl+C to stop; the scheduler runs while this is open)")
    if open_browser:
        import threading
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    serve(host=host, port=port)


@app.command()
def followups(
    limit: int = typer.Option(10, "--limit", "-l", help="Max follow-ups to handle."),
    headless: Optional[bool] = typer.Option(None, "--headless/--no-headless", help="Browser without a window. Default: follow HEADLESS in run_settings.env (live)."),
    model: str = typer.Option("sonnet", "--model", "-m", help="Claude model."),
) -> None:
    """Click account/email verification links automatically (complete_application & consent stay needs_human)."""
    _bootstrap()
    from applypilot.config import check_tier
    check_tier(3, "follow-ups")
    from applypilot.apply.followup import run_followups
    st = run_followups(limit=limit, headless=headless, model=model)
    console.print(f"Follow-ups: {st['done']} done, {st['needs_human']} need you, {st['failed']} failed"
                  + (" (paused: Claude unavailable)" if st["paused"] else "") + f" of {st['total']}.")


@app.command("cover-letter")
def cover_letter(
    url: str = typer.Option(..., "--url", help="The job's URL (jobs.url) to write the cover letter for."),
    dest: Optional[str] = typer.Option(None, "--dest", help="Also copy the PDF into this folder as <Name>_Cover_Letter.pdf."),
) -> None:
    """Write the cover letter for ONE job, on demand.

    The apply agent runs this only when the application form has a cover-letter field or upload,
    so letters are not produced in bulk. Prints COVER_LETTER_PDF=, COVER_LETTER_TXT= and the text.
    """
    _bootstrap()
    from applypilot.client import fixed_resume_mode
    if fixed_resume_mode():
        typer.echo("COVER_LETTER_ERROR=disabled: this candidate applies with his own resume only (fixed-resume mode)")
        raise typer.Exit(code=1)
    from applypilot.scoring.cover_letter import generate_for_job
    try:
        r = generate_for_job(url, validation_mode="strict", dest_dir=dest)
    except Exception as exc:
        typer.echo(f"COVER_LETTER_ERROR={exc}")
        raise typer.Exit(code=1)
    typer.echo(f"COVER_LETTER_PDF={r['pdf'] or 'N/A'}")
    typer.echo(f"COVER_LETTER_TXT={r['txt']}")
    typer.echo("COVER_LETTER_TEXT_BEGIN")
    typer.echo(r["text"])
    typer.echo("COVER_LETTER_TEXT_END")


@app.command("send-email")
def send_email(
    to: list[str] = typer.Option(..., "--to", help="Recipient address, exactly as shown in the posting (repeat for several, max 3)."),
    subject: str = typer.Option(..., "--subject", help="Subject line, in the posting's language."),
    body_file: Optional[str] = typer.Option(None, "--body-file", help="Plain-text file holding the message body."),
    body: Optional[str] = typer.Option(None, "--body", help="Plain-text message body (alternative to --body-file)."),
    attach: list[str] = typer.Option([], "--attach", help="PDF to attach (repeat). The tailored CV goes here."),
    job_url: Optional[str] = typer.Option(None, "--job-url", help="The job's URL (jobs.url): one draft per job, recorded in logs/email_drafts.jsonl."),
    cc: list[str] = typer.Option([], "--cc", help="Copy address (repeat), only when the posting names one."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate and print the draft without writing files."),
    force: bool = typer.Option(False, "--force", help="Save a new draft even if one for this job URL already exists."),
) -> None:
    """Create a local application email DRAFT (.eml + .json). Never sends automatically.

    Used by the apply agent for email-only postings ("send your CV to ...").
    Prints EMAIL_DRAFT_SAVED ... on success, EMAIL_ERROR=... (exit 1) otherwise.
    """
    _bootstrap()
    from applypilot.mailer import EmailError, create_application_draft

    if body is not None:
        body_text = body
    elif body_file:
        try:
            body_text = Path(body_file).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            typer.echo(f"EMAIL_ERROR=cannot read body file: {exc}")
            raise typer.Exit(code=1)
    else:
        typer.echo("EMAIL_ERROR=provide --body-file or --body")
        raise typer.Exit(code=1)

    try:
        rec = create_application_draft(
            to, subject, body_text, attach, job_url=job_url, cc=cc,
            dry_run=dry_run, force=force,
        )
    except EmailError as exc:
        typer.echo(f"EMAIL_ERROR={exc}")
        raise typer.Exit(code=1)
    if dry_run:
        typer.echo(f"EMAIL_DRY_RUN to={','.join(rec['to'])} subject={rec['subject']!r} "
                   f"attachments={','.join(rec['attachments']) or 'none'}")
        typer.echo("--- body ---")
        typer.echo(body_text.strip())
        return
    typer.echo(
        f"EMAIL_DRAFT_SAVED path={rec['draft_path']} to={','.join(rec['to'])} "
        f"subject={rec['subject']!r} message_id={rec['message_id']} "
        f"attachments={','.join(rec['attachments']) or 'none'}"
    )


@app.command("ask-code")
def ask_code(
    site: str = typer.Option(..., "--site", help="Name of the site that sent the email."),
    note: str = typer.Option("", "--note", help="Anything the person should know, e.g. that a code was rejected."),
    wait: int = typer.Option(240, "--wait", help="Seconds to wait before giving the agent a sign of life."),
) -> None:
    """Used by the apply agent: wait for a person to pass on an email verification code."""
    from applypilot.apply import email_code
    from applypilot.inbox import notify
    notify("ApplyPilot: email code needed", f"{site} {note}".strip() + f" | {email_code.command_hint()}")
    typer.echo(email_code.ask(site, note, wait=wait))


def _give_code(value: str, folder: Optional[Path], worker: Optional[int]) -> None:
    from applypilot.apply import email_code
    try:
        site = email_code.give(value, folder=folder, worker=None if worker is None else str(worker))
    except email_code.CodeError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1)
    console.print(f"[green]Passed on to the application at {site}.[/green]")


@app.command()
def code(
    value: str = typer.Argument(..., help="The code from the email, its https:// link in quotes, or done."),
    worker: Optional[int] = typer.Option(None, "--worker", help="Only when several applications are waiting."),
) -> None:
    """Pass an email verification code on to the application that waits for it."""
    _give_code(value, None, worker)


@app.command()
def status() -> None:
    """Show pipeline statistics from the database."""
    _bootstrap()

    from applypilot.database import get_stats

    stats = get_stats()

    console.print("\n[bold]ApplyPilot Pipeline Status[/bold]\n")

    # Summary table
    summary = Table(title="Pipeline Overview", show_header=True, header_style="bold cyan")
    summary.add_column("Metric", style="bold")
    summary.add_column("Count", justify="right")

    summary.add_row("Total jobs discovered", str(stats["total"]))
    summary.add_row("With full description", str(stats["with_description"]))
    summary.add_row("Pending enrichment", str(stats["pending_detail"]))
    summary.add_row("Enrichment errors", str(stats["detail_errors"]))
    summary.add_row("Scored by LLM", str(stats["scored"]))
    summary.add_row("Pending scoring", str(stats["unscored"]))
    summary.add_row("Tailored resumes", str(stats["tailored"]))
    summary.add_row("Pending tailoring (7+)", str(stats["untailored_eligible"]))
    summary.add_row("Cover letters", str(stats["with_cover_letter"]))
    summary.add_row("Ready to apply", str(stats["ready_to_apply"]))
    summary.add_row("Ready for review", str(stats["ready_for_review"]))
    summary.add_row("Applied", str(stats["applied"]))
    summary.add_row("Apply errors", str(stats["apply_errors"]))

    console.print(summary)

    # Score distribution
    if stats["score_distribution"]:
        dist_table = Table(title="\nScore Distribution", show_header=True, header_style="bold yellow")
        dist_table.add_column("Score", justify="center")
        dist_table.add_column("Count", justify="right")
        dist_table.add_column("Bar")

        max_count = max(count for _, count in stats["score_distribution"]) or 1
        for score, count in stats["score_distribution"]:
            bar_len = int(count / max_count * 30)
            if score >= 7:
                color = "green"
            elif score >= 5:
                color = "yellow"
            else:
                color = "red"
            bar = f"[{color}]{'=' * bar_len}[/{color}]"
            dist_table.add_row(str(score), str(count), bar)

        console.print(dist_table)

    # By site
    if stats["by_site"]:
        site_table = Table(title="\nJobs by Source", show_header=True, header_style="bold magenta")
        site_table.add_column("Site")
        site_table.add_column("Count", justify="right")

        for site, count in stats["by_site"]:
            site_table.add_row(site or "Unknown", str(count))

        console.print(site_table)

    console.print()


@app.command()
def add(
    url: str = typer.Argument(..., help="Link to the job posting (JobTeaser, referral, company site...)."),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="Job title (recommended when the page needs a login)."),
    company: Optional[str] = typer.Option(None, "--company", "-c", help="Employer name."),
    location: Optional[str] = typer.Option(None, "--location", "-l", help="Job location, e.g. 'Paris, France'."),
    file: Optional[str] = typer.Option(None, "--file", "-f", help="Text file holding the job description."),
    stdin: bool = typer.Option(False, "--stdin", help="Read the job description from standard input (macOS: pbpaste | applypilot add URL --stdin)."),
    score: bool = typer.Option(False, "--score", help="Score this job right away (needs a description)."),
) -> None:
    """Add one job posting by hand, e.g. from JobTeaser or a referral."""
    _bootstrap()
    import sys

    from applypilot.manual import ManualAddError, add_job, score_one

    description = None
    if file and stdin:
        console.print("[red]Use --file or --stdin, not both.[/red]")
        raise typer.Exit(code=1)
    if file:
        try:
            description = Path(file).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            console.print(f"[red]Cannot read {file}:[/red] {exc}")
            raise typer.Exit(code=1)
    elif stdin:
        description = sys.stdin.read()

    try:
        res = add_job(url, title=title, company=company, location=location, description=description)
    except ManualAddError as exc:
        console.print(f"[red]Not added:[/red] {exc}")
        raise typer.Exit(code=1)

    label = {"added": "[green]Added[/green]", "updated": "[green]Description added to existing job[/green]",
             "exists": "[yellow]Already in the database[/yellow]"}[res["status"]]
    console.print(f"{label} ({res['site']}): {res['url']}")
    if not res["enriched"]:
        console.print("[dim]No description yet: `applypilot run enrich` will try to read the page. "
                      "If it needs a login (school JobTeaser), copy the posting text and run "
                      "`pbpaste | applypilot add URL --stdin` instead.[/dim]")
        return
    if score:
        try:
            result = score_one(res["url"])
        except ManualAddError as exc:
            console.print(f"[red]Not scored:[/red] {exc}")
            raise typer.Exit(code=1)
        if result.get("score", 0) <= 0:
            console.print(f"[red]Scoring failed:[/red] {result.get('reasoning', '')[:200]}")
            raise typer.Exit(code=1)
        console.print(f"[bold]Score {result['score']}/10[/bold] — {result.get('reasoning', '')}")
        console.print("[dim]Next: `applypilot run tailor pdf --min-score 7`, then `applypilot apply --url "
                      f"{res['url']}`[/dim]")
    else:
        console.print("[dim]Next: `applypilot run score tailor pdf --min-score 7` (or add --score next time).[/dim]")


@app.command()
def dashboard() -> None:
    """Generate and open the HTML dashboard in your browser."""
    _bootstrap()

    from applypilot.view import open_dashboard

    open_dashboard()


@app.command()
def doctor() -> None:
    """Check your setup and diagnose missing requirements."""
    import shutil
    from applypilot.config import (
        load_env, PROFILE_PATH, RESUME_PATH, RESUME_PDF_PATH,
        SEARCH_CONFIG_PATH, ENV_PATH, get_chrome_path,
    )

    load_env()

    ok_mark = "[green]OK[/green]"
    fail_mark = "[red]MISSING[/red]"
    warn_mark = "[yellow]WARN[/yellow]"

    results: list[tuple[str, str, str]] = []  # (check, status, note)

    # --- Tier 1 checks ---
    # Profile
    if PROFILE_PATH.exists():
        results.append(("profile.json", ok_mark, str(PROFILE_PATH)))
    else:
        results.append(("profile.json", fail_mark, "Run 'applypilot init' to create"))

    # Resume
    if RESUME_PATH.exists():
        results.append(("resume.txt", ok_mark, str(RESUME_PATH)))
    elif RESUME_PDF_PATH.exists():
        results.append(("resume.txt", warn_mark, "Only PDF found — plain-text needed for AI stages"))
    else:
        results.append(("resume.txt", fail_mark, "Run 'applypilot init' to add your resume"))

    # Search config
    if SEARCH_CONFIG_PATH.exists():
        results.append(("searches.yaml", ok_mark, str(SEARCH_CONFIG_PATH)))
    else:
        results.append(("searches.yaml", warn_mark, "Will use example config — run 'applypilot init'"))

    # jobspy (discovery dep installed separately)
    try:
        import jobspy  # noqa: F401
        results.append(("python-jobspy", ok_mark, "Job board scraping available"))
    except ImportError:
        results.append(("python-jobspy", warn_mark,
                        "pip install --no-deps python-jobspy && pip install pydantic tls-client requests markdownify regex"))

    # --- Tier 2 checks ---
    import os
    has_gemini = bool(os.environ.get("GEMINI_API_KEY"))
    has_openai = bool(os.environ.get("OPENAI_API_KEY"))
    has_local = bool(os.environ.get("LLM_URL"))
    if has_gemini:
        model = os.environ.get("LLM_MODEL", "gemini-2.0-flash")
        results.append(("LLM API key", ok_mark, f"Gemini ({model})"))
    elif has_openai:
        model = os.environ.get("LLM_MODEL", "gpt-4o-mini")
        results.append(("LLM API key", ok_mark, f"OpenAI ({model})"))
    elif has_local:
        results.append(("LLM API key", ok_mark, f"Local: {os.environ.get('LLM_URL')}"))
    else:
        results.append(("LLM API key", fail_mark,
                        f"Set GEMINI_API_KEY in {ENV_PATH} (or run 'applypilot init')"))

    # France Travail API (optional discovery source)
    if os.environ.get("FRANCE_TRAVAIL_CLIENT_ID") and os.environ.get("FRANCE_TRAVAIL_CLIENT_SECRET"):
        results.append(("France Travail API", ok_mark, "credentials set"))
    else:
        results.append(("France Travail API", "[dim]optional[/dim]",
                        f"Set FRANCE_TRAVAIL_CLIENT_ID / _SECRET in {ENV_PATH} (free app on francetravail.io)"))

    # --- Tier 3 checks ---
    # Claude Code CLI
    claude_bin = shutil.which("claude")
    if claude_bin:
        results.append(("Claude Code CLI", ok_mark, claude_bin))
    else:
        results.append(("Claude Code CLI", fail_mark,
                        "Install from https://claude.ai/code (needed for auto-apply)"))

    # Chrome
    try:
        chrome_path = get_chrome_path()
        results.append(("Chrome/Chromium", ok_mark, chrome_path))
    except FileNotFoundError:
        results.append(("Chrome/Chromium", fail_mark,
                        "Install Chrome or set CHROME_PATH env var (needed for auto-apply)"))

    # Node.js / npx (for Playwright MCP)
    npx_bin = shutil.which("npx")
    if npx_bin:
        results.append(("Node.js (npx)", ok_mark, npx_bin))
    else:
        results.append(("Node.js (npx)", fail_mark,
                        "Install Node.js 18+ from nodejs.org (needed for auto-apply)"))

    # --- Render results ---
    console.print()
    console.print("[bold]ApplyPilot Doctor[/bold]\n")

    col_w = max(len(r[0]) for r in results) + 2
    for check, status, note in results:
        pad = " " * (col_w - len(check))
        console.print(f"  {check}{pad}{status}  [dim]{note}[/dim]")

    console.print()

    # Tier summary
    from applypilot.config import get_tier, TIER_LABELS
    tier = get_tier()
    console.print(f"[bold]Current tier: Tier {tier} — {TIER_LABELS[tier]}[/bold]")

    if tier == 1:
        console.print("[dim]  → Tier 2 unlocks: scoring, tailoring, cover letters (needs LLM API key)[/dim]")
        console.print("[dim]  → Tier 3 unlocks: auto-apply (needs Claude Code CLI + Chrome + Node.js)[/dim]")
    elif tier == 2:
        console.print("[dim]  → Tier 3 unlocks: auto-apply (needs Claude Code CLI + Chrome + Node.js)[/dim]")

    console.print()


# ── Client mode ─────────────────────────────────────────────────────────────
client_app = typer.Typer(help="Apply for a client: his own resume (never edited), company list, locations, salary.")
app.add_typer(client_app, name="client")


def _client_folder(name: str) -> Path:
    from applypilot.client_setup import CLIENTS_ROOT, slugify
    folder = CLIENTS_ROOT / slugify(name)
    if not (folder / "profile.json").exists():
        console.print(f"[red]No client '{name}' in {CLIENTS_ROOT}.[/red] See `applypilot client list`.")
        raise typer.Exit(code=1)
    return folder


def _client_env(folder: Path) -> dict:
    import os
    env = os.environ.copy()
    env["APPLYPILOT_DIR"] = str(folder)
    env.pop("CLAUDECODE", None)
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)
    return env


@client_app.command("new")
def client_new(
    name: str = typer.Argument(..., help="Client name, e.g. 'Jean Dupont'."),
    resume: str = typer.Option(..., "--resume", "-r", help="The client's resume (PDF). Used as is, never edited."),
    companies: str = typer.Option("", "--companies", "-c", help="Company list: .xlsx/.csv/.txt with a name column and a rank column."),
    preset: str = typer.Option("", "--preset", help="Built-in company list: global500_euronext100."),
    priority: str = typer.Option("company", "--priority", help="company (company > location > salary) or "
                                 "country (country > company > salary; give countries in order in --locations)."),
    recruiters: bool = typer.Option(False, "--recruiters", help="Accept recruitment-agency postings."),
    experience: str = typer.Option("", "--experience", help='Experience band the postings should ask, e.g. "7-8".'),
    min_employees: int = typer.Option(0, "--min-employees", help="Skip employers known to have fewer employees."),
    locations: str = typer.Option(..., "--locations", "-l", help="Ordered, ';'-separated, e.g. 'Paris, France; Lyon; Germany'."),
    salary: str = typer.Option("", "--salary", "-s", help="EUR gross per year: '45000-60000' or '45000'."),
    fact: list[str] = typer.Option([], "--fact", "-f", help="Profile fact key=value (repeat): email, phone, salutation, "
                                   "work_authorization, require_sponsorship, earliest_start_date, ..."),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace an existing client with the same name."),
) -> None:
    """Create a client workspace in one step (the LLM reads the resume once for profile + keywords)."""
    _bootstrap()
    import re as _re
    from applypilot.client_setup import ClientSetupError, create_client
    m = _re.fullmatch(r"\s*(\d+)\s*(?:[-–]\s*(\d+))?\s*", salary or "")
    if salary and not m:
        console.print("[red]--salary must look like 45000-60000 or 45000[/red]")
        raise typer.Exit(code=1)
    smin = int(m.group(1)) if m else None
    smax = int(m.group(2)) if m and m.group(2) else smin
    facts = {}
    for item in fact:
        if "=" not in item:
            console.print(f"[red]--fact needs key=value, got {item!r}[/red]")
            raise typer.Exit(code=1)
        k, v = item.split("=", 1)
        facts[k.strip()] = v.strip()
    try:
        res = create_client(name, Path(resume).expanduser().read_bytes(),
                            Path(companies).expanduser().read_bytes() if companies else None,
                            Path(companies).name if companies else "", locations, smin, smax, facts,
                            overwrite=overwrite, company_preset=preset or None, priority=priority,
                            accept_recruiters=recruiters, experience_years=experience or None,
                            min_employees=min_employees or None)
    except (ClientSetupError, OSError) as exc:
        console.print(f"[red]Client not created:[/red] {exc}")
        raise typer.Exit(code=1)
    console.print(f"[green]Client created:[/green] {res['folder']}")
    console.print(f"  Companies: {res['companies']} ({res['ranked']} with a rank)"
                  + (f" + built-in {res['company_preset']}" if res.get("company_preset") else "")
                  + f" · Locations: {', '.join(res['locations'])} · Priority: {' > '.join(res['priority'])}")
    console.print(f"  Search keywords: {', '.join(res['queries'])}")
    if res["missing_facts"]:
        console.print(f"[yellow]  Still missing (forms will stop on these): {', '.join(res['missing_facts'])}[/yellow]")
        console.print(f"  Edit them with: applypilot client ui {res['slug']}  (Profile page)")
    console.print(f"Next: applypilot client run {res['slug']} discover score tailor")


@client_app.command("countries")
def client_countries(name: str = typer.Argument(..., help="Client name."),
                     locations: str = typer.Argument(..., help='Countries / cities in priority order, '
                                                     'e.g. "Switzerland; Ireland; Canada".')) -> None:
    """Replace a client's countries (or cities); the order is the priority order."""
    from applypilot.client_setup import ClientSetupError, set_client_locations
    folder = _client_folder(name)
    try:
        cfg = set_client_locations(folder, locations)
    except ClientSetupError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1)
    console.print("Locations: " + " > ".join(l["location"] for l in cfg["locations"]))
    only_li = [l["location"] for l in cfg["locations"] if l.get("sites") == ["linkedin"]]
    if only_li:
        console.print(f"  LinkedIn only (no Indeed site): {', '.join(only_li)}")


@client_app.command("set")
def client_set(name: str = typer.Argument(..., help="Client name."),
               key: str = typer.Argument(..., help="Option, e.g. accept_recruiters, experience_years, salary_min."),
               value: str = typer.Argument(..., help='Value, e.g. false, "7-8", 95000.')) -> None:
    """Change one client option in its searches.yaml, e.g. `applypilot client set jean accept_recruiters false`.
    `years_total 13` writes the client's own years of experience in his profile. Postings excluded under the old
    rules are judged again; those that now pass wait for the next `client run NAME score`. The same value once more
    only judges the excluded postings again: nothing the AI has scored is scored twice."""
    import subprocess
    import sys
    from applypilot.client_setup import ClientSetupError, experience_settings, set_client_option, set_client_years
    folder = _client_folder(name)
    before = experience_settings(folder)
    try:
        if key == "years_total":
            console.print(f"{key} = {set_client_years(folder, int(value))}")
        else:
            console.print(f"{key} = {set_client_option(folder, key, value)[key]!r}")
    except (ClientSetupError, ValueError) as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1)
    if (folder / "applypilot.db").exists():
        args = ["client-recheck"] + ["--experience"] * (experience_settings(folder) != before)
        raise typer.Exit(code=subprocess.call([sys.executable, "-m", "applypilot.cli", *args], env=_client_env(folder)))


@app.command("client-recheck", hidden=True)
def client_recheck(experience: bool = typer.Option(False, "--experience")) -> None:
    """The part of `applypilot client set` that runs in the client's data folder."""
    from applypilot.client import reopen_postings
    from applypilot.database import init_db
    got = reopen_postings(init_db(), experience)
    if got["back"] or got["again"]:
        console.print(f"{got['back']} postings are no longer excluded, {got['again']} more are to be scored again.")
    else:
        console.print("No posting is affected.")


@client_app.command("list")
def client_list() -> None:
    """List client workspaces."""
    from applypilot.client_setup import CLIENTS_ROOT, list_clients
    items = list_clients()
    if not items:
        console.print(f"No clients yet in {CLIENTS_ROOT}.")
        return
    for c in items:
        missing = f" · missing: {', '.join(c['missing_facts'])}" if c.get("missing_facts") else ""
        console.print(f"[bold]{c['slug']}[/bold] ({c.get('name')}) · {c.get('companies')} companies · "
                      f"{', '.join(c.get('locations') or [])}{missing}")


@client_app.command("run", context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def client_run(ctx: typer.Context, name: str = typer.Argument(..., help="Client name.")) -> None:
    """Run any `applypilot run` stages for a client, e.g. `applypilot client run jean discover score tailor`."""
    import subprocess
    import sys
    folder = _client_folder(name)
    stages = list(ctx.args) or ["discover", "enrich", "score", "tailor", "--min-score", "6",
                                "--only", "jobspy,francetravail,workday"]
    raise typer.Exit(code=subprocess.call([sys.executable, "-m", "applypilot.cli", "run", *stages],
                                          env=_client_env(folder)))


@client_app.command("apply", context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def client_apply(ctx: typer.Context, name: str = typer.Argument(..., help="Client name.")) -> None:
    """`applypilot apply` for a client (review mode as usual), e.g. `applypilot client apply jean --limit 1`."""
    import subprocess
    import sys
    folder = _client_folder(name)
    raise typer.Exit(code=subprocess.call([sys.executable, "-m", "applypilot.cli", "apply", *ctx.args],
                                          env=_client_env(folder)))


@client_app.command("jobs")
def client_jobs(
    name: str = typer.Argument(..., help="Client name."),
    min_score: int = typer.Option(6, "--min-score", help="Lowest fit score to include."),
    recheck: bool = typer.Option(False, "--recheck", help="Open every link again, also those checked in the last 24 hours."),
    new_only: bool = typer.Option(False, "--new-only", help="Only postings not delivered in an earlier list."),
) -> None:
    """Excel list of matching postings with checked links, for a client who applies himself."""
    import subprocess
    import sys
    folder = _client_folder(name)
    args = ["job-list", "--min-score", str(min_score)]
    args += ["--recheck"] * recheck + ["--new-only"] * new_only
    raise typer.Exit(code=subprocess.call([sys.executable, "-m", "applypilot.cli", *args], env=_client_env(folder)))


@app.command("job-list", hidden=True)
def job_list(min_score: int = typer.Option(6, "--min-score"), recheck: bool = typer.Option(False, "--recheck"),
             new_only: bool = typer.Option(False, "--new-only")) -> None:
    """`applypilot client jobs`, inside the client's data folder."""
    _bootstrap()
    from rich.markup import escape
    from applypilot.client_export import export
    from applypilot.client_setup import CLIENTS_ROOT
    from applypilot.config import APP_DIR
    own = APP_DIR.parent != CLIENTS_ROOT
    out = export(min_score, recheck, new_only, progress=lambda m: console.print(f"[dim]{escape(m)}[/dim]"))
    if out["file"]:
        fresh = sum(1 for i in out["ready"] if i["new"])
        console.print(f"\n[bold green]{len(out['ready'])} 个职位链接已核实有效[/bold green]（{fresh} 个是新的）")
        for i in out["ready"]:
            console.print(f"  {i['fit_score']}  {i['country']} · {i['company'] or '?'} · {escape(i['title'][:60])}  [dim]{i['source']}[/dim]")
        console.print(f"{'你的职位名单' if own else '发给客户的文件'}：{out['file']}", soft_wrap=True)
    else:
        console.print(f"\n[yellow]没有可以直接{'投的' if own else '发给客户的'}职位。[/yellow]")
    if out["check"]:
        console.print(f"\n[yellow]{len(out['check'])} 个没能自动核实，请你打开看一眼[/yellow]（没有放进{'名单' if own else '客户的文件'}）")
        for i in out["check"]:
            console.print(f"  {i['fit_score']}  {i['company'] or '?'} · {escape(i['title'][:60])}\n     {escape(i['note'])}\n     {i['link']}",
                          soft_wrap=True)
        console.print(f"清单：{out['check_file']}", soft_wrap=True)
    if out["closed"]:
        console.print(f"\n[dim]{len(out['closed'])} 个已经关闭，去掉了："
                      + "；".join(f"{i['company'] or '?'} {escape(i['title'][:40])}" for i in out["closed"]) + "[/dim]")
    if out["dropped"]:
        console.print(f"\n[dim]{len(out['dropped'])} 个读完完整描述后不再符合要求，去掉了："
                      + "；".join(f"{i['company'] or '?'} {escape(i['title'][:40])}" for i in out["dropped"]) + "[/dim]")


@client_app.command("link")
def client_link(
    name: str = typer.Argument(..., help="Client name."),
    posting: str = typer.Argument(..., help="Link of the posting, as shown in the list."),
    to: Optional[str] = typer.Option(None, "--to", help="Better link you found, e.g. on the employer's own site."),
    closed: bool = typer.Option(False, "--closed", help="The posting is closed: leave it out."),
) -> None:
    """Record what you saw when you opened a posting by hand (works, or closed), then run `client jobs` again."""
    import os
    os.environ["APPLYPILOT_DIR"] = str(_client_folder(name))
    from applypilot.client_export import set_link
    from applypilot.database import init_db
    try:
        n = set_link(posting, to, closed, conn=init_db(Path(os.environ["APPLYPILOT_DIR"]) / "applypilot.db"))
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1)
    if not n:
        console.print("[red]No posting with this link for this client.[/red]")
        raise typer.Exit(code=1)
    console.print("[green]Noted: " + ("closed, left out of the list." if closed else "link confirmed.") + "[/green]")


@client_app.command("code")
def client_code(
    name: str = typer.Argument(..., help="Client name."),
    value: str = typer.Argument(..., help="The code from the email, its https:// link in quotes, or done."),
    worker: Optional[int] = typer.Option(None, "--worker", help="Only when several applications are waiting."),
) -> None:
    """Pass an email verification code on to a client's application, e.g. `applypilot client code jean 123456`."""
    _give_code(value, _client_folder(name), worker)


@client_app.command("ui")
def client_ui(name: str = typer.Argument(..., help="Client name."),
              port: int = typer.Option(8766, "--port", "-p", help="Port (your own console uses 8765).")) -> None:
    """Open the client's own console (postings, review queue, profile) on another port."""
    import subprocess
    import sys
    folder = _client_folder(name)
    raise typer.Exit(code=subprocess.call([sys.executable, "-m", "applypilot.cli", "ui", "--port", str(port)],
                                          env=_client_env(folder)))


# ── Your own search, with the steps of a client's ───────────────────────────
my_app = typer.Typer(help="Your own job search, same steps as for a client: search, free rules, score, checked Excel list.")
app.add_typer(my_app, name="my")


def _my_folder(ready: bool = True) -> Path:
    from applypilot.client import client_settings
    from applypilot.client_setup import CLIENTS_ROOT
    from applypilot.config import APP_DIR
    problem = None
    if APP_DIR.parent == CLIENTS_ROOT:
        problem = f"{APP_DIR} 是客户的文件夹，这个命令只用于你自己的求职。"
    elif not (APP_DIR / "profile.json").exists():
        problem = f"{APP_DIR} 里没有你的资料 (profile.json)。"
    elif ready and not client_settings():
        problem = "还没有设置。先运行一次：applypilot my setup"
    if problem:
        console.print(f"[red]{problem}[/red]", soft_wrap=True)
        raise typer.Exit(code=1)
    return APP_DIR


@my_app.command("setup")
def my_setup() -> None:
    """Once: add the client-style rules to your own searches.yaml (the old file is kept in backups/)."""
    from applypilot.own_search import OwnSetupError, set_up
    folder = _my_folder(ready=False)
    try:
        got = set_up(folder)
    except OwnSetupError as e:
        console.print(f"[red]没有改动：{e}[/red]", soft_wrap=True)
        raise typer.Exit(code=1)
    b = got["block"]
    console.print("[green]设置好了。[/green]" if got["new"] else "已经设置过了，没有改动。")
    console.print(f"  国家：{', '.join(b.get('countries') or [])} · 城市优先：{', '.join(b.get('locations') or [])}")
    if b.get("site_searches"):
        console.print(f"  公司官网上搜：{', '.join(b['site_searches'])}")
    if b.get("experience_years"):
        console.print(f"  经验：要求 {b['experience_years'][-1] + 1} 年以上的不看")
    if b.get("level") == "junior":
        console.print("  不看：实习、alternance、总监级；保留：VIE、graduate programme")
    if got["backup"]:
        console.print(f"  旧设置的备份：{got['backup']}", soft_wrap=True)
    console.print("下一步：applypilot my run")


@my_app.command("rules")
def my_rules(
    country: str = typer.Option("", "--country", help='Where, e.g. France (the whole country) or "France; Belgium".'),
    salary: str = typer.Option("", "--salary", help="EUR gross a year, e.g. 42000-55000."),
    min_employees: Optional[int] = typer.Option(None, "--min-employees", help="Smallest company size, e.g. 1000."),
) -> None:
    """Change your own limits; postings already found are judged again. Without options: show them."""
    from applypilot.client import client_settings
    from applypilot.database import init_db
    from applypilot.own_search import OwnSetupError, change_rules, judge_again
    folder = _my_folder()
    changing = bool(country or salary or min_employees is not None)
    try:
        b = change_rules(folder, country, salary, min_employees) if changing else client_settings()
    except OwnSetupError as e:
        console.print(f"[red]没有改动：{e}[/red]", soft_wrap=True)
        raise typer.Exit(code=1)
    console.print("[green]改好了，旧设置在 backups 文件夹里。[/green]" if changing else "你现在的条件：")
    console.print(f"  国家：{', '.join(b.get('countries') or [])}" + ("" if b.get("locations") else "，全国都看"))
    if b.get("salary_min"):
        console.print(f"  薪资：{b['salary_min']:,}–{b['salary_max']:,} 欧（写明最高不到 {b['salary_min']:,} 的不看，没写的保留）")
    if b.get("min_employees"):
        console.print(f"  公司：{b['min_employees']:,} 人以上，按集团算（查不到人数的单独列出来）")
    if changing:
        got = judge_again(init_db())
        console.print(f"  原来名单上的职位：{got['out']} 个不符合新条件，{got['again']} 个下次运行时重新打分")


@my_app.command("run", context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def my_run(ctx: typer.Context) -> None:
    """Search, read, score, then the Excel list. With arguments: only those `applypilot run` stages."""
    import subprocess
    import sys
    from applypilot.database import init_db
    from applypilot.own_search import retry_failed
    env = _client_env(_my_folder())
    if again := retry_failed(init_db()):
        console.print(f"上次有 {again} 个职位打分失败，这次重新打分。")
    stages = list(ctx.args) or ["discover", "enrich", "score", "--only", "jobspy,francetravail,workday"]
    code = subprocess.call([sys.executable, "-m", "applypilot.cli", "run", *stages], env=env)
    if not code and not ctx.args:
        code = subprocess.call([sys.executable, "-m", "applypilot.cli", "job-list"], env=env)
    raise typer.Exit(code=code)


@my_app.command("jobs")
def my_jobs(
    min_score: int = typer.Option(6, "--min-score", help="Lowest fit score to include."),
    recheck: bool = typer.Option(False, "--recheck", help="Open every link again, also those checked in the last 24 hours."),
    new_only: bool = typer.Option(False, "--new-only", help="Only postings that were not in an earlier list."),
) -> None:
    """Excel list of matching postings with checked links, without a new search."""
    _my_folder()
    job_list(min_score, recheck, new_only)


@my_app.command("link")
def my_link(
    posting: str = typer.Argument(..., help="Link of the posting, as shown in the list."),
    to: Optional[str] = typer.Option(None, "--to", help="Better link you found, e.g. on the employer's own site."),
    closed: bool = typer.Option(False, "--closed", help="The posting is closed: leave it out."),
) -> None:
    """Record what you saw when you opened a posting by hand (works, or closed), then run `my jobs` again."""
    from applypilot.client_export import set_link
    from applypilot.database import init_db
    _my_folder()
    try:
        n = set_link(posting, to, closed, conn=init_db())
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1)
    _my_noted(n, "记下了：职位已关闭，不再列出。" if closed else "记下了：链接有效。")


@my_app.command("applied")
def my_applied(posting: str = typer.Argument(..., help="Link of the posting, as shown in the list.")) -> None:
    """You applied: the posting leaves the list."""
    from applypilot.client_export import set_applied
    from applypilot.database import init_db
    _my_folder()
    _my_noted(set_applied(posting, conn=init_db()), "记下了：已投，以后的名单不再列出。")


def _my_noted(rows: int, text: str) -> None:
    console.print(f"[green]{text}[/green]" if rows else "[red]找不到这个链接，请从名单里复制完整的链接。[/red]")
    if not rows:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
