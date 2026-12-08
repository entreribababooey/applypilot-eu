"""ApplyPilot Pipeline Orchestrator.

Runs pipeline stages in sequence or concurrently (streaming mode).

Usage (via CLI):
    applypilot run                        # all stages, sequential
    applypilot run --stream               # all stages, concurrent
    applypilot run discover enrich        # specific stages
    applypilot run score tailor cover     # LLM-only stages
    applypilot run --dry-run              # preview without executing
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from applypilot.config import load_env, ensure_dirs
from applypilot.database import init_db, get_connection, get_stats

log = logging.getLogger(__name__)
console = Console()


# ---------------------------------------------------------------------------
# Stage definitions
# ---------------------------------------------------------------------------

STAGE_ORDER = ("discover", "enrich", "score", "tailor", "cover", "pdf")

DISCOVER_SOURCES = ("jobspy", "francetravail", "apec", "alerts", "workday", "smartextract")


def parse_discover_only(values: list[str] | str | None) -> list[str] | None:
    """Parse and validate `--only` source filters for the discover stage.

    Accepts comma-separated strings and/or lists (e.g. "jobspy,smartextract"
    or ["jobspy", "smartextract"]). Returns None when omitted (run all), or
    a deduplicated list of validated source names in canonical order.
    """
    if values is None:
        return None
    raw_items = [values] if isinstance(values, str) else list(values)
    selected: list[str] = []
    for item in raw_items:
        for part in str(item).split(","):
            name = part.strip().lower()
            if not name:
                continue
            if name not in DISCOVER_SOURCES:
                raise ValueError(
                    f"Unknown discover source: '{name}'. "
                    f"Valid choices: {', '.join(DISCOVER_SOURCES)}"
                )
            if name not in selected:
                selected.append(name)
    if not selected:
        raise ValueError(
            f"--only requires at least one source. "
            f"Valid choices: {', '.join(DISCOVER_SOURCES)}"
        )
    return [s for s in DISCOVER_SOURCES if s in selected]

STAGE_META: dict[str, dict] = {
    "discover": {"desc": "Job discovery (JobSpy + France Travail + APEC + alerts + Workday + smart extract)"},
    "enrich":   {"desc": "Detail enrichment (full descriptions + apply URLs)"},
    "score":    {"desc": "LLM scoring (fit 1-10)"},
    "tailor":   {"desc": "Resume tailoring (LLM + validation)"},
    "cover":    {"desc": "Cover letter generation"},
    "pdf":      {"desc": "PDF conversion (tailored resumes + cover letters)"},
}

# Upstream dependency: a stage only finishes when its upstream is done AND
# it has no remaining pending work.
_UPSTREAM: dict[str, str | None] = {
    "discover": None,
    "enrich":   "discover",
    "score":    "enrich",
    "tailor":   "score",
    "cover":    "tailor",
    "pdf":      "cover",
}


# ---------------------------------------------------------------------------
# Individual stage runners
# ---------------------------------------------------------------------------

def _run_discover(workers: int = 1, only: list[str] | None = None) -> dict:
    """Stage: Job discovery — JobSpy, alerts, Workday, and smart-extract scrapers."""
    active = set(parse_discover_only(only) or DISCOVER_SOURCES)
    stats: dict = {src: "skipped" for src in DISCOVER_SOURCES}

    # JobSpy
    if "jobspy" in active:
        console.print("  [cyan]JobSpy full crawl...[/cyan]")
        try:
            from applypilot.discovery.jobspy import run_discovery
            run_discovery()
            stats["jobspy"] = "ok"
        except Exception as e:
            log.error("JobSpy crawl failed: %s", e)
            console.print(f"  [red]JobSpy error:[/red] {e}")
            stats["jobspy"] = f"error: {e}"

    # France Travail official API (needs FRANCE_TRAVAIL_CLIENT_ID / SECRET)
    if "francetravail" in active:
        console.print("  [cyan]France Travail API...[/cyan]")
        try:
            from applypilot.discovery.francetravail import is_configured, run_francetravail_discovery
            if not is_configured():
                console.print("  [dim]France Travail: no API credentials in api_keys.env, skipped.[/dim]")
                stats["francetravail"] = "skipped (no credentials)"
            else:
                ft = run_francetravail_discovery()
                console.print(f"  France Travail: {ft['found']} found, {ft['new']} new, {ft['errors']} errors")
                stats["francetravail"] = "ok" if not ft["errors"] else f"partial ({ft['errors']} errors)"
        except Exception as e:
            log.error("France Travail failed: %s", e)
            console.print(f"  [red]France Travail error:[/red] {e}")
            stats["francetravail"] = f"error: {e}"

    # APEC public search web service (experimental)
    if "apec" in active:
        console.print("  [cyan]APEC (experimental)...[/cyan]")
        try:
            from applypilot.discovery.apec import run_apec_discovery
            ap = run_apec_discovery()
            if ap.get("disabled"):
                console.print("  [dim]APEC: disabled in searches.yaml, skipped.[/dim]")
                stats["apec"] = "skipped (disabled)"
            elif ap.get("blocked"):
                console.print("  [yellow]APEC: blocked by the site's anti-bot check. Set apec: {enabled: false} "
                              "and use `applypilot add URL --stdin` for APEC offers.[/yellow]")
                stats["apec"] = "skipped (blocked by anti-bot)"
            else:
                console.print(f"  APEC: {ap['found']} found, {ap['new']} new, {ap['details']} with full text, "
                              f"{ap['errors']} errors")
                stats["apec"] = "ok" if not ap["errors"] else f"partial ({ap['errors']} errors)"
        except Exception as e:
            log.error("APEC failed: %s", e)
            console.print(f"  [red]APEC error:[/red] {e}")
            stats["apec"] = f"error: {e}"

    # Job-alert emails (HelloWork cannot be crawled; its alerts can be read)
    if "alerts" in active:
        console.print("  [cyan]Job-alert emails...[/cyan]")
        try:
            from applypilot.discovery.alerts import ingest_alerts
            a = ingest_alerts()
            console.print(f"  Job alerts: {a['emails']} emails, {a['new']} new postings")
            stats["alerts"] = "ok"
        except Exception as e:
            log.error("Job-alert emails failed: %s", e)
            console.print(f"  [red]Job-alert emails error:[/red] {e}")
            stats["alerts"] = f"error: {e}"

    # Workday corporate scraper
    if "workday" in active:
        console.print("  [cyan]Workday corporate scraper...[/cyan]")
        try:
            from applypilot.discovery.workday import run_workday_discovery
            run_workday_discovery(workers=workers)
            stats["workday"] = "ok"
        except Exception as e:
            log.error("Workday scraper failed: %s", e)
            console.print(f"  [red]Workday error:[/red] {e}")
            stats["workday"] = f"error: {e}"

    # Smart extract
    if "smartextract" in active:
        console.print("  [cyan]Smart extract (AI-powered scraping)...[/cyan]")
        try:
            from applypilot.discovery.smartextract import run_smart_extract
            run_smart_extract(workers=workers)
            stats["smartextract"] = "ok"
        except Exception as e:
            log.error("Smart extract failed: %s", e)
            console.print(f"  [red]Smart extract error:[/red] {e}")
            stats["smartextract"] = f"error: {e}"

    return stats


def _run_enrich(workers: int = 1) -> dict:
    """Stage: Detail enrichment — scrape full descriptions and apply URLs."""
    try:
        from applypilot.enrichment.detail import run_enrichment
        # limit=0 = no per-site cap (user rule 2026-11-03: "don't put any limits"); the default of
        # 100 per site per run had built a backlog of ~1,900 never-enriched postings.
        run_enrichment(limit=0, workers=workers)
        return {"status": "ok"}
    except Exception as e:
        log.error("Enrichment failed: %s", e)
        return {"status": f"error: {e}"}


def _run_score() -> dict:
    """Stage: LLM scoring — assign fit scores 1-10."""
    try:
        from applypilot.scoring.scorer import run_scoring
        run_scoring()
        return {"status": "ok"}
    except Exception as e:
        log.error("Scoring failed: %s", e)
        return {"status": f"error: {e}"}


def _run_tailor(min_score: int = 7, validation_mode: str = "normal") -> dict:
    """Stage: Resume tailoring — generate tailored resumes for high-fit jobs."""
    try:
        from applypilot.scoring.tailor import run_tailoring
        # limit=0 = no cap (user rule 2026-11-03: "don't put any limits"). The default of 20 per call
        # left 70 of 90 scored jobs untailored in a one-shot nightly round. Stream mode re-polls anyway.
        run_tailoring(min_score=min_score, validation_mode=validation_mode, limit=0)
        return {"status": "ok"}
    except Exception as e:
        log.error("Tailoring failed: %s", e)
        return {"status": f"error: {e}"}


def _run_cover(min_score: int = 7, validation_mode: str = "normal") -> dict:
    """Stage: Cover letter generation."""
    try:
        from applypilot.client import fixed_resume_mode
        if fixed_resume_mode():
            log.info("Fixed-resume mode: no AI cover letters.")
            return {"status": "ok"}
        from applypilot.scoring.cover_letter import run_cover_letters
        run_cover_letters(min_score=min_score, validation_mode=validation_mode, limit=0)  # 0 = no cap
        return {"status": "ok"}
    except Exception as e:
        log.error("Cover letter generation failed: %s", e)
        return {"status": f"error: {e}"}


def _run_pdf() -> dict:
    """Stage: PDF conversion — convert tailored resumes and cover letters to PDF."""
    try:
        from applypilot.scoring.pdf import batch_convert
        batch_convert()
        return {"status": "ok"}
    except Exception as e:
        log.error("PDF conversion failed: %s", e)
        return {"status": f"error: {e}"}


# Map stage names to their runner functions
_STAGE_RUNNERS: dict[str, callable] = {
    "discover": _run_discover,
    "enrich":   _run_enrich,
    "score":    _run_score,
    "tailor":   _run_tailor,
    "cover":    _run_cover,
    "pdf":      _run_pdf,
}


# ---------------------------------------------------------------------------
# Stage resolution
# ---------------------------------------------------------------------------

def _resolve_stages(stage_names: list[str]) -> list[str]:
    """Resolve 'all' and validate/order stage names."""
    if "all" in stage_names:
        return list(STAGE_ORDER)

    resolved = []
    for name in stage_names:
        if name not in STAGE_META:
            console.print(
                f"[red]Unknown stage:[/red] '{name}'. "
                f"Available: {', '.join(STAGE_ORDER)}, all"
            )
            raise SystemExit(1)
        if name not in resolved:
            resolved.append(name)

    # Maintain canonical order
    return [s for s in STAGE_ORDER if s in resolved]


# ---------------------------------------------------------------------------
# Streaming pipeline helpers
# ---------------------------------------------------------------------------

class _StageTracker:
    """Thread-safe tracker for which stages have finished producing work."""

    def __init__(self):
        self._events: dict[str, threading.Event] = {
            stage: threading.Event() for stage in STAGE_ORDER
        }
        self._results: dict[str, dict] = {}
        self._lock = threading.Lock()

    def mark_done(self, stage: str, result: dict | None = None) -> None:
        with self._lock:
            self._results[stage] = result or {"status": "ok"}
        self._events[stage].set()

    def is_done(self, stage: str) -> bool:
        return self._events[stage].is_set()

    def wait(self, stage: str, timeout: float | None = None) -> bool:
        return self._events[stage].wait(timeout=timeout)

    def get_results(self) -> dict[str, dict]:
        with self._lock:
            return dict(self._results)


# SQL to count pending work for each stage
_PENDING_SQL: dict[str, str] = {
    "enrich": "SELECT COUNT(*) FROM jobs WHERE detail_scraped_at IS NULL",
    "score":  "SELECT COUNT(*) FROM jobs WHERE full_description IS NOT NULL AND fit_score IS NULL",
    "tailor": (
        "SELECT COUNT(*) FROM jobs WHERE fit_score >= ? "
        "AND full_description IS NOT NULL "
        "AND tailored_resume_path IS NULL "
        "AND COALESCE(tailor_attempts, 0) < 5"
    ),
    "cover": (
        "SELECT COUNT(*) FROM jobs WHERE tailored_resume_path IS NOT NULL "
        "AND (cover_letter_path IS NULL OR cover_letter_path = '') "
        "AND COALESCE(cover_attempts, 0) < 5"
    ),
    "pdf": (
        "SELECT COUNT(*) FROM jobs WHERE tailored_resume_path IS NOT NULL "
        "AND tailored_resume_path LIKE '%.txt'"
    ),
}

# How long to sleep between polling loops in streaming mode (seconds)
_STREAM_POLL_INTERVAL = 10


def _count_pending(stage: str, min_score: int = 7) -> int:
    """Count pending work items for a stage.

    The count must agree with what the stage's runner will actually process: a count that
    never reaches zero makes the streaming loop re-run the stage back to back. On 2026-11-03
    the launchd pipeline spun at 180 % CPU for seven hours (95 MB log) because 1,450 Glassdoor
    rows are skipped by the scraper and every resume row keeps its .txt path in the DB.
    """
    if stage == "pdf":
        # Same rule as pdf.batch_convert: .txt files in the tailored folder with no .pdf next to them.
        from applypilot.config import TAILORED_DIR
        if not TAILORED_DIR.exists():
            return 0
        return sum(1 for f in TAILORED_DIR.glob("*.txt")
                   if not f.name.endswith("_JOB.txt") and not f.with_suffix(".pdf").exists())
    sql = _PENDING_SQL.get(stage)
    if sql is None:
        return 0
    if stage == "enrich":
        from applypilot.enrichment.detail import SKIP_DETAIL_SITES
        sql += "".join(f" AND site != '{site}'" for site in sorted(SKIP_DETAIL_SITES))
    conn = get_connection()
    if "?" in sql:
        return conn.execute(sql, (min_score,)).fetchone()[0]
    return conn.execute(sql).fetchone()[0]


def _run_stage_streaming(
    stage: str,
    tracker: _StageTracker,
    stop_event: threading.Event,
    min_score: int = 7,
    workers: int = 1,
    validation_mode: str = "normal",
    discover_only: list[str] | None = None,
) -> None:
    """Run a single stage in streaming mode: loop until upstream done + no work.

    For discover: runs once, then marks done.
    For all others: polls DB for pending work, runs the batch processor,
    and repeats until upstream is done and no pending work remains.
    """
    runner = _STAGE_RUNNERS[stage]
    kwargs: dict = {}
    if stage in ("tailor", "cover"):
        kwargs["min_score"] = min_score
        kwargs["validation_mode"] = validation_mode
    if stage in ("discover", "enrich"):
        kwargs["workers"] = workers
    if stage == "discover" and discover_only is not None:
        kwargs["only"] = discover_only

    upstream = _UPSTREAM[stage]

    if stage == "discover":
        # Discover runs once (its sub-scrapers already do their full crawl)
        try:
            result = runner(**kwargs)
            tracker.mark_done(stage, result)
        except Exception as e:
            log.exception("Stage '%s' crashed", stage)
            tracker.mark_done(stage, {"status": f"error: {e}"})
        return

    # For downstream stages: loop until upstream done + no pending work
    passes = 0
    while not stop_event.is_set():
        # Wait for upstream to start producing work (first pass only)
        if passes == 0 and upstream and not tracker.is_done(upstream):
            # Wait a bit for upstream to produce some work before first run
            tracker.wait(upstream, timeout=_STREAM_POLL_INTERVAL)

        pending = _count_pending(stage, min_score)

        if pending > 0:
            try:
                runner(**kwargs)
                passes += 1
            except Exception as e:
                log.error("Stage '%s' error (pass %d): %s", stage, passes, e)
                passes += 1
            # A pass that left the backlog as it was did no work (the runner disagrees with the
            # pending count, or every item failed). Never re-run immediately: finish the stage if
            # nothing more can arrive, otherwise wait a poll interval before trying again.
            left = _count_pending(stage, min_score)
            if left >= pending:
                if upstream is None or tracker.is_done(upstream):
                    log.info("Stage '%s': %d item(s) left that it cannot process now; finishing",
                             stage, left)
                    break
                if stop_event.wait(timeout=_STREAM_POLL_INTERVAL):
                    break
        else:
            # No work right now
            upstream_done = upstream is None or tracker.is_done(upstream)
            if upstream_done:
                # No work and upstream is done — this stage is finished
                break
            # Upstream still running, wait and retry
            if stop_event.wait(timeout=_STREAM_POLL_INTERVAL):
                break  # Stop requested

    tracker.mark_done(stage, {"status": "ok", "passes": passes})


# ---------------------------------------------------------------------------
# Pipeline orchestrators
# ---------------------------------------------------------------------------

def _run_sequential(ordered: list[str], min_score: int, workers: int = 1,
                    validation_mode: str = "normal",
                    discover_only: list[str] | None = None) -> dict:
    """Execute stages one at a time (original behavior)."""
    results: list[dict] = []
    errors: dict[str, str] = {}
    pipeline_start = time.time()

    for name in ordered:
        meta = STAGE_META[name]
        console.print(f"\n{'=' * 70}")
        console.print(f"  [bold]STAGE: {name}[/bold] — {meta['desc']}")
        console.print(f"  Started: {datetime.now().strftime('%H:%M:%S')}")
        console.print(f"{'=' * 70}")

        t0 = time.time()
        runner = _STAGE_RUNNERS[name]

        try:
            kwargs: dict = {}
            if name in ("tailor", "cover"):
                kwargs["min_score"] = min_score
                kwargs["validation_mode"] = validation_mode
            if name in ("discover", "enrich"):
                kwargs["workers"] = workers
            if name == "discover" and discover_only is not None:
                kwargs["only"] = discover_only
            result = runner(**kwargs)
            elapsed = time.time() - t0

            status = "ok"
            if isinstance(result, dict):
                status = result.get("status", "ok")
                if name == "discover":
                    sub_errors = [
                        f"{k}: {v}" for k, v in result.items()
                        if isinstance(v, str) and v.startswith("error")
                    ]
                    if sub_errors:
                        status = "partial"

        except Exception as e:
            elapsed = time.time() - t0
            status = f"error: {e}"
            log.exception("Stage '%s' crashed", name)
            console.print(f"\n  [red]STAGE FAILED:[/red] {e}")

        results.append({"stage": name, "status": status, "elapsed": elapsed})
        if status not in ("ok", "partial"):
            errors[name] = status

        console.print(f"\n  Stage '{name}' completed in {elapsed:.1f}s — {status}")

    total_elapsed = time.time() - pipeline_start
    return {"stages": results, "errors": errors, "elapsed": total_elapsed}


def _run_streaming(ordered: list[str], min_score: int, workers: int = 1,
                   validation_mode: str = "normal",
                   discover_only: list[str] | None = None) -> dict:
    """Execute stages concurrently with DB as conveyor belt."""
    tracker = _StageTracker()
    stop_event = threading.Event()
    pipeline_start = time.time()

    console.print(f"\n  [bold cyan]STREAMING MODE[/bold cyan] — stages run concurrently")
    console.print(f"  Poll interval: {_STREAM_POLL_INTERVAL}s\n")

    # Mark stages NOT in `ordered` as done so downstream doesn't wait for them
    for stage in STAGE_ORDER:
        if stage not in ordered:
            tracker.mark_done(stage, {"status": "skipped"})

    # Launch each stage in its own thread
    threads: dict[str, threading.Thread] = {}
    start_times: dict[str, float] = {}

    for name in ordered:
        start_times[name] = time.time()
        t = threading.Thread(
            target=_run_stage_streaming,
            args=(name, tracker, stop_event, min_score, workers, validation_mode, discover_only),
            name=f"stage-{name}",
            daemon=True,
        )
        threads[name] = t
        t.start()
        console.print(f"  [dim]Started thread:[/dim] {name}")

    # Wait for all threads to finish
    try:
        for name in ordered:
            threads[name].join()
            elapsed = time.time() - start_times[name]
            console.print(
                f"  [green]Completed:[/green] {name} ({elapsed:.1f}s)"
            )
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted — stopping stages...[/yellow]")
        stop_event.set()
        for t in threads.values():
            t.join(timeout=10)

    total_elapsed = time.time() - pipeline_start

    # Build results from tracker
    all_results = tracker.get_results()
    results: list[dict] = []
    errors: dict[str, str] = {}

    for name in ordered:
        r = all_results.get(name, {"status": "unknown"})
        elapsed = time.time() - start_times.get(name, pipeline_start)
        status = r.get("status", "ok")

        results.append({"stage": name, "status": status, "elapsed": elapsed})
        if status not in ("ok", "partial", "skipped"):
            errors[name] = status

    return {"stages": results, "errors": errors, "elapsed": total_elapsed}


def run_pipeline(
    stages: list[str] | None = None,
    min_score: int = 7,
    dry_run: bool = False,
    stream: bool = False,
    workers: int = 1,
    validation_mode: str = "normal",
    discover_only: list[str] | None = None,
) -> dict:
    """Run pipeline stages.

    Args:
        stages: List of stage names, or None / ["all"] for full pipeline.
        min_score: Minimum fit score for tailor/cover stages.
        dry_run: If True, preview stages without executing.
        stream: If True, run stages concurrently (streaming mode).
        workers: Number of parallel threads for discovery/enrichment stages.
        discover_only: Optional list of discover sources to run (subset of DISCOVER_SOURCES).

    Returns:
        Dict with keys: stages (list of result dicts), errors (dict), elapsed (float).
    """
    # Validate --only before touching DB
    parsed_only = parse_discover_only(discover_only)

    # Bootstrap
    load_env()
    ensure_dirs()
    init_db()

    # Resolve stages
    if stages is None:
        stages = ["all"]
    ordered = _resolve_stages(stages)

    # Banner
    mode = "streaming" if stream else "sequential"
    console.print()
    console.print(Panel.fit(
        f"[bold]ApplyPilot Pipeline[/bold] ({mode})",
        border_style="blue",
    ))
    console.print(f"  Min score:  {min_score}")
    console.print(f"  Workers:    {workers}")
    console.print(f"  Validation: {validation_mode}")
    console.print(f"  Stages:     {' -> '.join(ordered)}")
    if parsed_only is not None and "discover" in ordered:
        console.print(f"  Discover:   {', '.join(parsed_only)}")

    # Pre-run stats
    pre_stats = get_stats()
    console.print(f"  DB:        {pre_stats['total']} jobs, {pre_stats['pending_detail']} pending enrichment")

    if dry_run:
        console.print(f"\n  [yellow]DRY RUN[/yellow] — would execute ({mode}):")
        for name in ordered:
            meta = STAGE_META[name]
            desc = meta["desc"]
            if name == "discover" and parsed_only is not None:
                desc = f"Job discovery (only: {', '.join(parsed_only)})"
            console.print(f"    {name:<12s}  {desc}")
        console.print(f"\n  No changes made.")
        return {"stages": [], "errors": {}, "elapsed": 0.0}

    # Execute
    if stream:
        result = _run_streaming(ordered, min_score, workers=workers,
                                validation_mode=validation_mode,
                                discover_only=parsed_only)
    else:
        result = _run_sequential(ordered, min_score, workers=workers,
                                 validation_mode=validation_mode,
                                 discover_only=parsed_only)

    # Summary table
    console.print(f"\n{'=' * 70}")
    summary = Table(title="Pipeline Summary", show_header=True, header_style="bold")
    summary.add_column("Stage", style="bold")
    summary.add_column("Status")
    summary.add_column("Time", justify="right")

    for r in result["stages"]:
        elapsed_str = f"{r['elapsed']:.1f}s"
        status_display = r["status"][:30]
        if r["status"] == "ok":
            style = "green"
        elif r["status"] in ("partial", "skipped"):
            style = "yellow"
        else:
            style = "red"
        summary.add_row(r["stage"], f"[{style}]{status_display}[/{style}]", elapsed_str)

    summary.add_row("", "", "")
    summary.add_row("[bold]Total[/bold]", "", f"[bold]{result['elapsed']:.1f}s[/bold]")
    console.print(summary)

    # Final DB stats
    final = get_stats()
    console.print(f"\n  [bold]DB Final State:[/bold]")
    console.print(f"    Total jobs:     {final['total']}")
    console.print(f"    With desc:      {final['with_description']}")
    console.print(f"    Scored:         {final['scored']}")
    console.print(f"    Tailored:       {final['tailored']}")
    console.print(f"    Cover letters:  {final['with_cover_letter']}")
    console.print(f"    Ready to apply: {final['ready_to_apply']}")
    console.print(f"    Applied:        {final['applied']}")
    console.print(f"{'=' * 70}\n")

    return result
