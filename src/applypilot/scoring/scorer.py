"""Job fit scoring: LLM-powered evaluation of candidate-job match quality.

Scores jobs on a 1-10 scale by comparing the user's resume against each
job description. All personal data is loaded at runtime from the user's
profile and resume file.
"""

import json
import logging
import re
import time
from datetime import datetime, timezone

from applypilot import pause
from applypilot.config import RESUME_PATH, load_profile
from applypilot.database import get_connection, get_jobs_by_stage
from applypilot.lang import OTHER_LANG_NAMES, detect_other_language
from applypilot.llm import get_client

log = logging.getLogger(__name__)


# ── Scoring Prompt ────────────────────────────────────────────────────────

DEFAULT_POSTING_LANGUAGES = ["English", "French"]
DEFAULT_CONTRACT_TYPES = ["CDI", "CDD", "VIE", "graduate_programme", "interim"]
LEVEL_FLOOR_MIN_EUR = 70000      # a salary floor from this level on means a senior candidate
DESCRIPTION_CHARS = 12000        # what the model reads of a posting; the requirements often come last

# Asked for when small employers are not wanted and the job board gives no headcount (client.min_employees)
EMPLOYEES_LINE = """
EMPLOYEES: [headcount of the employer, with the whole group it belongs to, as one plain number such as 1500: from the posting, or from your own knowledge when you are sure of the company; otherwise the word unknown. It never changes the score]"""

DEFAULT_CAPS = {
    "language": 3,
    "unrelated_role": 3,
    "transferable_role": 5,
    "excluded_contract": 3,
    "over_senior": 5,
    "unmet_must_have": 4,
}

# Built dynamically from profile.json at runtime (see build_score_prompt),
# so no candidate-specific role, stack, gender or region is hardcoded.
SCORE_PROMPT = """You are a job fit evaluator for one specific candidate ({candidate_summary}), who reads and works in {languages}. Given the candidate's resume and a job posting, score how good a target the posting is for THIS candidate to apply to. A high score means "apply now"; a low score means "do not bother".

CANDIDATE FACTS: {experience_fact}; highest degree: {education}; working languages: {languages}. Trust these over any assumption from dates in the resume.

HARD CAPS (check these first; the lowest applicable cap wins; name the cap in the reasoning):
1. Posting language. The candidate reads {languages_and}: postings written in ANY of these languages are NEVER capped for language. Only a description written mainly in some other language without a complete version in one of {languages_and} is capped: at most {cap_language}. A bilingual posting that carries a complete version in one of {languages_and} is fine.
2. Role fit:
   - Target roles / domains (in any equivalent title wording or language): {target_roles}.
   - Transferable / adjacent roles: {transferable_roles}. When the role is not a direct target role above but its core work clearly transfers from the candidate's background: at most {cap_transferable_role}.
   - Excluded or unrelated roles ({excluded_roles}): at most {cap_unrelated_role}.
3. Contract type & career stage:
   - Accepted contract types: {accepted_contracts}.
   - {entry_level_rule}
   - {internship_rule}
   - Work-study / apprenticeship roles (alternance, apprentissage, contrat d'apprentissage, contrat de professionnalisation, apprenticeship, Werkstudent) are ALWAYS excluded: at most {cap_contract}.
   - {phd_rule}Any contract type clearly outside the accepted list above: at most {cap_contract}.
4. Seniority: {seniority_rule}
5. A must-have the candidate cannot meet, limited to three cases: fluency in a language outside {languages}; a specific citizenship or nationality (including a security clearance the posting ties to nationality); or the posting says visa sponsorship is not offered for a job where the candidate would need it ({sponsorship}): at most {cap_must_have}. Any other requirement the candidate lacks (a certification, a degree, a tool) is an ordinary gap, never a cap.

{years_guidance}

SCORE (after the caps):
- 9-10: direct target role matching the candidate's core skills, stack and background with no real gap.
- 7-8: direct target role where the candidate covers most requirements and the remaining gaps are easy to bridge (an adjacent tool/framework, another business domain, or nice-to-have skills).
- 5-6: target role with one key mandatory requirement genuinely missing (a core specialism or primary tool the candidate has never used), OR a transferable role capped at {cap_transferable_role}.
- 3-4: capped by a rule above, or only loosely adjacent to the candidate's background.
- 1-2: unrelated field or unwanted posting language.

Count in favour: {count_in_favour}.
Count against: {count_against}. {location_note}

RESPOND IN EXACTLY THIS FORMAT (no other text):
SCORE: [1-10]
KEYWORDS: [comma-separated ATS keywords from the job description that match or could match the candidate]
REASONING: [2-3 sentences in English, whatever the posting's language: which cap applied if any, the main match, the main gap]"""

_SYSTEM_PROMPT_CACHE: tuple[str, str] | None = None


def _as_bool(value, default: bool) -> bool:
    """Parse booleans from JSON bools or UI string values."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on"):
        return True
    if text in ("0", "false", "no", "n", "off"):
        return False
    return default


def _as_list(value) -> list[str]:
    """Coerce a list or comma-separated string into a clean list of non-empty strings."""
    if not value:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _parse_years(raw) -> int | None:
    """Parse candidate years of experience (preserving 0 for new graduates)."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    m = re.search(r"\d+", str(raw))
    return int(m.group()) if m else None


def _join_list(items: list[str], joiner: str = "or") -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + f" {joiner} " + items[-1]


def _posting_languages_list(profile: dict | None = None) -> list[str]:
    prof = profile if profile is not None else (load_profile() or {})
    langs = _as_list((prof.get("languages") or {}).get("posting_languages"))
    return langs or list(DEFAULT_POSTING_LANGUAGES)


def _posting_languages(joiner: str = "or", profile: dict | None = None) -> str:
    """'English or French' (or '... and French'): the languages a posting may be
    written in (profile languages.posting_languages, else the default)."""
    return _join_list(_posting_languages_list(profile), joiner=joiner)


def _flatten_skills(profile: dict, limit: int = 30) -> list[str]:
    boundary = profile.get("skills_boundary") or {}
    out: list[str] = []
    for key, items in boundary.items():
        if key in ("spoken_languages", "forbidden_skills"):
            continue
        if isinstance(items, list):
            for item in items:
                s = str(item).strip()
                if s and s not in out:
                    out.append(s)
                    if len(out) >= limit:
                        return out
    return out


def build_score_prompt(profile: dict | None = None) -> str:
    """Build the scoring system prompt entirely from profile.json."""
    prof = profile if profile is not None else (load_profile() or {})
    scoring = prof.get("scoring") or {}
    exp = prof.get("experience") or {}
    personal = prof.get("personal") or {}
    avail = prof.get("availability") or {}
    work_auth = prof.get("work_authorization") or {}

    # Experience years (0 is valid for fresh graduates)
    years = _parse_years(exp.get("years_of_experience_total"))
    education = exp.get("education_level") or "Master's degree"
    sponsorship = (
        work_auth.get("sponsorship_rule")
        or "sponsorship is needed for on-site or hybrid jobs outside the candidate's authorized country"
    )

    # Target, transferable and excluded roles
    target_roles = (
        _as_list(scoring.get("target_roles"))
        or _as_list(exp.get("target_roles"))
        or _as_list(exp.get("target_role"))
        or _as_list(personal.get("current_job_title"))
    )
    transferable_roles = (
        _as_list(scoring.get("transferable_roles"))
        or _as_list(exp.get("transferable_roles"))
    )
    excluded_roles = _as_list(scoring.get("excluded_roles"))

    target_roles_str = ", ".join(target_roles) if target_roles else "roles matching the candidate's core background in the resume"
    transferable_roles_str = (
        ", ".join(transferable_roles)
        if transferable_roles
        else "adjacent roles where the candidate's core skills from the resume clearly transfer"
    )
    excluded_roles_str = (
        ", ".join(excluded_roles)
        if excluded_roles
        else "roles outside the target and transferable directions above"
    )

    candidate_summary = (
        str(scoring.get("candidate_summary") or "").strip()
        or (f"targeting {', '.join(target_roles[:4])}" if target_roles else "described in the resume")
    )

    # Contract types & career stage (configurable)
    accepted_contracts = _as_list(scoring.get("accepted_contract_types")) or list(DEFAULT_CONTRACT_TYPES)
    allow_entry_level = _as_bool(scoring.get("allow_entry_level"), default=True)
    allow_internship = _as_bool(scoring.get("allow_internship"), default=False)
    exclude_management = _as_bool(scoring.get("exclude_management_roles"), default=True)

    caps_cfg = scoring.get("caps") if isinstance(scoring.get("caps"), dict) else {}
    caps = {k: int(caps_cfg.get(k, v)) for k, v in DEFAULT_CAPS.items()}

    if allow_entry_level:
        entry_level_rule = (
            "Junior, entry-level, and graduate-programme roles are valid targets and are NEVER capped for being entry-level."
        )
    else:
        entry_level_rule = (
            f"Graduate-programme or entry-level-only roles are excluded: at most {caps['excluded_contract']}."
        )

    if allow_internship:
        internship_rule = (
            "Internships (stage, stagiaire, intern, Praktikum, tirocinio) are accepted and NOT capped."
        )
    else:
        internship_rule = (
            f"Internships (stage, stagiaire, intern, Praktikum, tirocinio) are excluded: at most {caps['excluded_contract']}."
        )

    phd_accepted = any(c.lower() in ("phd", "doctorat", "cifre", "thèse") for c in accepted_contracts)
    phd_rule = "" if phd_accepted else "PhD / doctoral positions (thèse, PhD, doctorat) and "

    # Years of experience and seniority thresholds
    max_extra_full = int(scoring.get("max_extra_years_full_match", 2))
    max_extra_cap = int(scoring.get("max_extra_years_before_cap", 5))
    if years is None:
        experience_fact = "experience level as stated in the resume"
        years_cap = int(scoring.get("max_years_cap", 5))
        years_guidance = (
            "YEARS OF EXPERIENCE: compare the posting's requested years against the resume. "
            f"A posting asking up to {max_extra_full} years more than the candidate has is still a full match "
            "(take off at most one point and never let it block a 7). "
            f"A posting asking {max_extra_full + 1} to {max_extra_cap - 1} years more: take off two points."
        )
    else:
        experience_fact = (
            "entry-level / new graduate (0 years of full-time post-graduation experience; internships/projects as shown in the resume)"
            if years == 0
            else f"about {years} year(s) of professional experience"
        )
        years_cap = int(scoring.get("max_years_cap", years + max_extra_cap))
        full_max = years + max_extra_full
        mid_lo = full_max + 1
        mid_hi = max(mid_lo, years_cap - 1)
        years_guidance = (
            f"YEARS OF EXPERIENCE: the candidate has about {years} year(s) of experience. "
            f"A posting asking up to {full_max} years is still a full match on experience: take off at most one point and never let it block a 7. "
            f"A posting asking {mid_lo} to {mid_hi} years: take off two points. "
            "Seniority labels alone (e.g. 'confirmé', 'experienced') without excessive year requirements are not an automatic cap."
        )

    if exclude_management:
        seniority_rule = (
            f"Roles that genuinely require people management (managing direct reports / encadrement d'équipe / "
            f"hierarchically leading a team, e.g. Director, VP, Head of, Principal, Staff) "
            f"or any role asking for {years_cap}+ years of experience: at most {caps['over_senior']}. "
            f"Do NOT cap based on the word 'Manager' in a title alone: individual-contributor or project roles "
            f"(such as Product Manager, Account Manager, Chef de projet, Chargé(e) de..., or Consultant) "
            f"are NOT capped unless the posting actually requires managing direct reports or {years_cap}+ years."
        )
    else:
        seniority_rule = f"Any role asking for {years_cap}+ years of experience: at most {caps['over_senior']}."

    # Experience band asked by the client (client.experience_years)
    try:
        from applypilot.client import client_settings, experience_range
        band = experience_range(client_settings() or {})
    except Exception:
        band = None
    if band and band[0] > 0:             # from 0 years on, the rule on years of experience says it all
        seniority_rule += (
            f" EXPERIENCE BAND: the candidate targets roles asking about {band[0]}-{band[1]} years of experience. "
            f"A role whose requirement clearly starts above {band[1]} years (\"{band[1] + 2}+ years\"): "
            f"at most 3. A role asking clearly less than {band[0]} years at most (e.g. \"{max(1, band[0] - 5)}-{max(2, band[0] - 3)} years\"): at most 4. "
            f"Anything in between, also \"{band[1]} years\", is no reason to take points off."
        )

    # In-house only (client mode with exclude_agencies, or scoring.in_house_only)
    in_house = scoring.get("in_house_only")
    if in_house is None:
        try:
            from applypilot.client import client_settings, excludes_agencies
            cs = client_settings()
            in_house = bool(cs) and excludes_agencies(cs)
        except Exception:
            in_house = False
    if in_house:
        seniority_rule += (
            " IN-HOUSE ONLY: the candidate only wants in-house (client-side) roles. A role at an advertising, media, "
            "PR, digital or marketing agency, a consultancy or an IT-services firm, or any role whose main job is "
            "serving external clients' marketing (client service, account / business director for clients, agency new "
            "business and pitches), or that requires an agency background: at most 2, and say so in the reasoning."
        )

    # Level floor (client mode with a high salary floor, or scoring.level_floor_eur): roles well below
    # the candidate's level are capped, since the candidate would not take them.
    floor_eur = scoring.get("level_floor_eur")
    if floor_eur is None:
        try:
            from applypilot.client import client_settings
            floor_eur = (client_settings() or {}).get("salary_min")
        except Exception:
            floor_eur = None
    try:
        floor_eur = int(float(floor_eur)) if floor_eur else 0
    except (TypeError, ValueError):
        floor_eur = 0
    if floor_eur >= LEVEL_FLOOR_MIN_EUR:
        level = f"about {years} years of experience and " if years else ""
        entry_level_rule = (f"Internship, graduate-programme, entry-level and junior roles are excluded: at most "
                            f"{caps['excluded_contract']}.")
        seniority_rule += (
            f" LEVEL FLOOR: the candidate has {level}targets roles paid at least {floor_eur:,} EUR gross a year "
            f"(about that much in CHF/GBP). Roles clearly below that level are at most 3: assistant, junior, "
            f"coordinator, executive, specialist, associate, analyst, officer or representative individual-contributor "
            f"roles, sales development (SDR/BDR), account executive, and any role whose posted pay is clearly below the "
            f"floor. Manager roles without ownership of a team, a budget, a region or a global scope: at most 5. "
            f"Director, Head of, VP, Lead / Senior Lead and senior managers owning a team, a region or a global scope "
            f"are the targets and are NOT capped for seniority."
        )

    # Positive / negative preferences & location note
    in_favour = _as_list(scoring.get("count_in_favour")) or _flatten_skills(prof)
    count_in_favour_str = (
        ", ".join(in_favour) if in_favour else "skills, tools, and domain experience shown in the resume"
    )
    against = _as_list(scoring.get("count_against"))
    base_against = "a certification, degree or tool the candidate lacks (ordinary gap)"
    count_against_str = "; ".join(against + [base_against]) if against else base_against

    location_note = str(scoring.get("location_note") or "").strip()
    if not location_note:
        reloc = str(avail.get("relocation") or "").strip()
        country = str(personal.get("country") or "").strip()
        if reloc:
            location_note = f"Location / mobility: {reloc}."
        elif country:
            location_note = f"Candidate target/base country: {country}."
        else:
            location_note = "Evaluate location compatibility using the candidate's profile and resume."

    prompt = SCORE_PROMPT + (EMPLOYEES_LINE if _asks_headcount() else "")
    return prompt.format(
        candidate_summary=candidate_summary,
        experience_fact=experience_fact,
        education=education,
        languages=_posting_languages("or", prof),
        languages_and=_posting_languages("and", prof),
        target_roles=target_roles_str,
        transferable_roles=transferable_roles_str,
        excluded_roles=excluded_roles_str,
        accepted_contracts=", ".join(accepted_contracts),
        entry_level_rule=entry_level_rule,
        internship_rule=internship_rule,
        phd_rule=phd_rule,
        seniority_rule=seniority_rule,
        sponsorship=sponsorship,
        years_guidance=years_guidance,
        count_in_favour=count_in_favour_str,
        count_against=count_against_str,
        location_note=location_note,
        cap_language=caps["language"],
        cap_unrelated_role=caps["unrelated_role"],
        cap_transferable_role=caps["transferable_role"],
        cap_contract=caps["excluded_contract"],
        cap_senior=caps["over_senior"],
        cap_must_have=caps["unmet_must_have"],
    )


def _asks_headcount() -> bool:
    try:
        from applypilot.client import asks_size, client_settings
        return asks_size(client_settings() or {})
    except Exception:
        return False


def _client_floor():
    try:
        from applypilot.client import client_settings
        return (client_settings() or {}).get("salary_min")
    except Exception:
        return None


def _client_band():
    try:
        from applypilot.client import client_settings, experience_range
        return experience_range(client_settings() or {})
    except Exception:
        return None


def _client_in_house():
    try:
        from applypilot.client import client_settings, excludes_agencies
        cs = client_settings()
        return bool(cs) and excludes_agencies(cs)
    except Exception:
        return None


def _system_prompt(profile: dict | None = None) -> str:
    """Return the rendered scoring prompt, refreshing automatically when profile.json changes."""
    global _SYSTEM_PROMPT_CACHE
    if profile is not None:
        return build_score_prompt(profile)
    prof = load_profile() or {}
    key = json.dumps(
        {
            "scoring": prof.get("scoring"),
            "experience": prof.get("experience"),
            "languages": prof.get("languages"),
            "work_authorization": prof.get("work_authorization"),
            "availability": prof.get("availability"),
            "skills_boundary": prof.get("skills_boundary"),
            "client_floor": _client_floor(),
            "client_in_house": _client_in_house(),
            "client_band": _client_band(),
            "headcount": _asks_headcount(),
            "personal": {
                "country": (prof.get("personal") or {}).get("country"),
                "current_job_title": (prof.get("personal") or {}).get("current_job_title"),
            },
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    if _SYSTEM_PROMPT_CACHE is None or _SYSTEM_PROMPT_CACHE[0] != key:
        _SYSTEM_PROMPT_CACHE = (key, build_score_prompt(prof))
    return _SYSTEM_PROMPT_CACHE[1]


def _parse_score_response(response: str) -> dict:
    """Parse the LLM's score response into structured data.

    Args:
        response: Raw LLM response text.

    Returns:
        {"score": int, "keywords": str, "reasoning": str}, and "employees" when it was asked for
    """
    score = 0
    keywords = ""
    extra = {}
    reasoning = response

    for line in response.split("\n"):
        line = line.strip()
        if line.startswith("SCORE:"):
            try:
                score = int(re.search(r"\d+", line).group())
                score = max(1, min(10, score))
            except (AttributeError, ValueError):
                score = 0
        elif line.startswith("KEYWORDS:"):
            keywords = line.replace("KEYWORDS:", "").strip()
        elif line.startswith("REASONING:"):
            reasoning = line.replace("REASONING:", "").strip()
        elif line.startswith("EMPLOYEES:"):
            extra["employees"] = line.replace("EMPLOYEES:", "").strip()[:40]

    return {"score": score, "keywords": keywords, "reasoning": reasoning, **extra}


def score_job(resume_text: str, job: dict, profile: dict | None = None) -> dict:
    """Score a single job against the resume.

    Args:
        resume_text: The candidate's full resume text.
        job: Job dict with keys: title, site, location, full_description.
        profile: Optional profile dict override (defaults to load_profile()).

    Returns:
        {"score": int, "keywords": str, "reasoning": str}
    """
    # Postings clearly written in a language the candidate does not read are not wanted:
    # decide here and save the model call (bilingual or unclear texts still go to the model).
    allowed_langs = {lang.lower() for lang in _posting_languages_list(profile)}
    other = detect_other_language(job.get("full_description"))
    if other:
        lang_label = OTHER_LANG_NAMES[other]
        # Respect user's posting_languages if they explicitly included a language from _OTHER_MARKERS
        if not any(part.strip().lower() in allowed_langs for part in re.split(r"\bor\b|,", lang_label)):
            return {
                "score": 2,
                "keywords": "",
                "reasoning": (
                    f"Cap 1: the posting is written in {lang_label}; only postings in "
                    f"{_posting_languages('or', profile)} are wanted."
                ),
            }

    job_text = (
        f"TITLE: {job['title']}\n"
        f"COMPANY: {job.get('company') or job['site']}\n"
        f"LOCATION: {job.get('location', 'N/A')}\n\n"
        f"DESCRIPTION:\n{(job.get('full_description') or '')[:DESCRIPTION_CHARS]}"
    )

    messages = [
        {"role": "system", "content": _system_prompt(profile)},
        {"role": "user", "content": f"RESUME:\n{resume_text}\n\n---\n\nJOB POSTING:\n{job_text}"},
    ]

    try:
        client = get_client()
        response = client.chat(messages, max_tokens=512, temperature=0.2)
        return _parse_score_response(response)
    except Exception as e:
        log.error("LLM error scoring job '%s': %s", job.get("title", "?"), e)
        return {"score": 0, "keywords": "", "reasoning": f"LLM error: {e}"}


def run_scoring(limit: int = 0, rescore: bool = False) -> dict:
    """Score unscored jobs that have full descriptions.

    Args:
        limit: Maximum number of jobs to score in this run.
        rescore: If True, re-score all jobs (not just unscored ones).

    Returns:
        {"scored": int, "errors": int, "elapsed": float, "distribution": list}
    """
    try:
        from applypilot.client import apply_client_filters
        apply_client_filters()
    except Exception as e:  # never block scoring on a client-rules problem
        log.error("Client rules failed: %s", e)
    resume_text = RESUME_PATH.read_text(encoding="utf-8")
    conn = get_connection()

    if rescore:
        query = "SELECT * FROM jobs WHERE full_description IS NOT NULL"
        if limit > 0:
            query += f" LIMIT {limit}"
        jobs = conn.execute(query).fetchall()
    else:
        jobs = get_jobs_by_stage(conn=conn, stage="pending_score", limit=limit)

    if not jobs:
        log.info("No unscored jobs with descriptions found.")
        return {"scored": 0, "errors": 0, "elapsed": 0.0, "distribution": []}

    # Convert sqlite3.Row to dicts if needed
    if jobs and not isinstance(jobs[0], dict):
        columns = jobs[0].keys()
        jobs = [dict(zip(columns, row)) for row in jobs]

    log.info("Scoring %d jobs sequentially...", len(jobs))
    t0 = time.time()
    completed = 0
    errors = 0
    results: list[dict] = []

    for job in jobs:
        pause.wait_if_paused("pipeline")
        result = score_job(resume_text, job)
        result["url"] = job["url"]
        completed += 1

        if result["score"] == 0:
            errors += 1

        results.append(result)

        log.info(
            "[%d/%d] score=%d  %s",
            completed, len(jobs), result["score"], job.get("title", "?")[:60],
        )

        # Write each score immediately so downstream stages (and a crash) never
        # lose a whole pass, and so the write lock is held for microseconds.
        conn.execute(
            "UPDATE jobs SET fit_score = ?, score_reasoning = ?, scored_at = ? WHERE url = ?",
            (result["score"], f"{result['keywords']}\n{result['reasoning']}",
             datetime.now(timezone.utc).isoformat(), result["url"]),
        )
        if result.get("employees"):                # the job board's own figure wins
            conn.execute("UPDATE jobs SET company_employees = ? WHERE url = ? AND COALESCE(company_employees, '') = ''",
                         (result["employees"], result["url"]))
        conn.commit()

    try:
        from applypilot.client import compute_priority
        compute_priority(conn)
    except Exception as e:
        log.error("Client priority failed: %s", e)

    elapsed = time.time() - t0
    log.info("Done: %d scored in %.1fs (%.1f jobs/sec)", len(results), elapsed, len(results) / elapsed if elapsed > 0 else 0)

    # Score distribution
    dist = conn.execute("""
        SELECT fit_score, COUNT(*) FROM jobs
        WHERE fit_score IS NOT NULL
        GROUP BY fit_score ORDER BY fit_score DESC
    """).fetchall()
    distribution = [(row[0], row[1]) for row in dist]

    return {
        "scored": len(results),
        "errors": errors,
        "elapsed": elapsed,
        "distribution": distribution,
    }
