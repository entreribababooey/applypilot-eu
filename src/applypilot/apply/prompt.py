"""Prompt builder for the autonomous job application agent.

Constructs the full instruction prompt that tells Claude Code / the AI agent
how to fill out a job application form using Playwright MCP tools. All
personal data is loaded from the user's profile -- nothing is hardcoded.
"""

import logging
import shutil
from datetime import datetime
from pathlib import Path

from applypilot import config

logger = logging.getLogger(__name__)


def _flatten_allowed_skills(profile: dict) -> list[str]:
    """Flatten allowed skills from profile.skills_boundary (excluding forbidden_skills)."""
    boundary = (profile or {}).get("skills_boundary") or {}
    out: list[str] = []
    seen: set[str] = set()
    for key, items in boundary.items():
        if key == "forbidden_skills":
            continue
        if isinstance(items, (list, tuple, set)):
            for item in items:
                s = str(item).strip()
                if s and s.lower() not in seen:
                    seen.add(s.lower())
                    out.append(s)
    return out


def _screening_facts(profile: dict) -> dict[str, str]:
    """Collect optional verified screening facts from profile.screening_answers and personal.extra_facts."""
    personal = (profile or {}).get("personal") or {}
    extra = personal.get("extra_facts") or {}
    screening = (profile or {}).get("screening_answers") or {}
    merged: dict[str, str] = {}
    for src in (extra, screening):
        if isinstance(src, dict):
            for k, v in src.items():
                if v is not None and str(v).strip() != "":
                    merged[str(k)] = str(v).strip()
    return merged


_SITE_SOURCE_NAMES: dict[str, str] = {
    "linkedin": "LinkedIn",
    "indeed": "Indeed",
    "welcometothejungle": "Welcome to the Jungle",
    "wttj": "Welcome to the Jungle",
    "apec": "APEC",
    "francetravail": "France Travail",
    "france_travail": "France Travail",
    "france travail": "France Travail",
    "hellowork": "HelloWork",
    "glassdoor": "Glassdoor",
    "jobteaser": "JobTeaser",
    "monster": "Monster",
    "cadremploi": "Cadremploi",
}


def _how_heard_source(profile: dict, job: dict | None = None) -> str:
    """Resolve 'How did you hear about us?' truthfully: profile first, else the job's DB source."""
    facts = _screening_facts(profile)
    if facts.get("how_heard"):
        return facts["how_heard"]
    if job:
        site = str(job.get("site") or "").strip()
        strategy = str(job.get("strategy") or "").strip().lower()
        if site:
            mapped = _SITE_SOURCE_NAMES.get(site.lower())
            if mapped:
                return mapped
            if strategy == "workday_api":
                return f"Company career site ({site})"
            return site
    return "Company career site"


def _build_profile_summary(profile: dict, job: dict | None = None) -> str:
    """Format the applicant profile section of the prompt.

    Reads all relevant fields from the profile dict and returns a
    human-readable multi-line summary for the agent. Never invents defaults
    for missing personal, screening, or availability facts.
    """
    p = profile
    personal = p["personal"]
    work_auth = p["work_authorization"]
    comp = p["compensation"]
    exp = p.get("experience", {})
    avail = p.get("availability", {})
    eeo = p.get("eeo_voluntary", {})

    lines = [
        f"Name: {personal['full_name']}",
        f"Email: {personal['email']}",
        f"Phone: {personal['phone']}",
    ]

    salutation = personal.get("salutation") or personal.get("title")
    if salutation:
        lines.append(f"Salutation / Title: {salutation}")
    if personal.get("gender"):
        lines.append(f"Gender (mandatory forms): {personal['gender']}")

    # Address -- handle optional fields gracefully
    addr_parts = [
        personal.get("address", ""),
        personal.get("city", ""),
        personal.get("province_state", ""),
        personal.get("country", ""),
        personal.get("postal_code", ""),
    ]
    lines.append(f"Address: {', '.join(part for part in addr_parts if part)}")

    if personal.get("linkedin_url"):
        lines.append(f"LinkedIn: {personal['linkedin_url']}")
    if personal.get("github_url"):
        lines.append(f"GitHub: {personal['github_url']}")
    if personal.get("portfolio_url"):
        lines.append(f"Portfolio: {personal['portfolio_url']}")
    if personal.get("website_url"):
        lines.append(f"Website: {personal['website_url']}")

    # Work authorization
    lines.append(f"Work Auth: {work_auth.get('legally_authorized_to_work', 'NOT SET IN PROFILE')}")
    lines.append(f"Sponsorship Needed: {work_auth.get('require_sponsorship', 'NOT SET IN PROFILE')}")
    if work_auth.get("work_permit_type"):
        lines.append(f"Work Permit: {work_auth['work_permit_type']}")

    # Compensation
    currency = comp.get("salary_currency", "EUR")
    salary_line = f"Salary Expectation: {comp['salary_expectation']} {currency} brut annuel (gross per year)"
    if comp.get("salary_notes"):
        salary_line += f" (notes: {comp['salary_notes']})"
    lines.append(salary_line)

    # Experience
    if exp.get("years_of_experience_total") not in (None, ""):
        lines.append(f"Years Experience: {exp['years_of_experience_total']}")
    if exp.get("education_level"):
        lines.append(f"Education: {exp['education_level']}")

    # Availability (strictly from profile -- never fabricate missing values)
    avail_labels = [
        ("earliest_start_date", "Earliest Start Date"),
        ("notice_period", "Notice Period"),
        ("relocation", "Relocation"),
        ("travel", "Willingness to Travel"),
        ("willing_to_travel", "Willingness to Travel"),
        ("work_arrangement", "Work Arrangement (Remote/Hybrid/Onsite)"),
        ("onsite", "Onsite / Hybrid"),
        ("contract_types", "Accepted Contract Types"),
        ("available_for_full_time", "Available for Full-Time"),
        ("available_for_contract", "Available for Contract"),
        ("overtime", "Overtime / Shifts"),
        ("shifts", "Shifts"),
        ("open_to_other_roles", "Open to Other Roles"),
        ("references_on_request", "References on Request"),
    ]
    seen_avail: set[str] = set()
    for key, label in avail_labels:
        val = avail.get(key)
        if val not in (None, "", []):
            val_str = ", ".join(str(x) for x in val) if isinstance(val, list) else str(val)
            lines.append(f"{label}: {val_str}")
            seen_avail.add(key)
    for key, val in avail.items():
        if key not in seen_avail and not str(key).startswith("_") and val not in (None, "", []):
            val_str = ", ".join(str(x) for x in val) if isinstance(val, list) else str(val)
            lines.append(f"{str(key).replace('_', ' ').title()}: {val_str}")

    # Verified extra facts and compliance/screening answers (from profile only -- NO hardcoded Yes/No!)
    screening_facts = _screening_facts(p)
    for key, val in screening_facts.items():
        if not key.startswith("_") and key != "how_heard":
            lines.append(f"{key.replace('_', ' ').title()}: {val}")

    # How heard: profile.screening_answers.how_heard takes priority, else truthful DB job source
    lines.append(f"How Heard About Role: {_how_heard_source(p, job)}")

    # Allowed skills boundary (source of truth alongside RESUME TEXT for tool/skill questions)
    allowed_skills = _flatten_allowed_skills(p)
    if allowed_skills:
        lines.append(f"Verified Skills & Tools (skills_boundary): {', '.join(allowed_skills)}")

    lines.append(
        "STRICT FACT RULE: Any fact, compliance answer (e.g. age 18+, background check, felony/criminal history, "
        "previously worked here, date of birth, ID numbers, nationality), or availability "
        "preference NOT listed above is UNKNOWN. Never guess or invent it. "
        "If a form requires it, stop immediately and output RESULT:FAILED:missing_required_<field>."
    )

    # Voluntary EEO (only what is in profile; voluntary decline defaults apply strictly to optional EEO forms)
    if eeo:
        if eeo.get("gender"):
            lines.append(f"Voluntary EEO Gender: {eeo['gender']}")
        if eeo.get("race_ethnicity"):
            lines.append(f"Voluntary EEO Race: {eeo['race_ethnicity']}")
        if eeo.get("veteran_status"):
            lines.append(f"Voluntary EEO Veteran: {eeo['veteran_status']}")
        if eeo.get("disability_status"):
            lines.append(f"Voluntary EEO Disability: {eeo['disability_status']}")

    return "\n".join(lines)


def _build_location_check(profile: dict, search_config: dict) -> str:
    """Build the location eligibility check section of the prompt.

    Uses the accept_patterns from search config to determine which cities
    are acceptable for hybrid/onsite roles.
    """
    personal = profile["personal"]
    location_cfg = search_config.get("location", {})
    accept_patterns = location_cfg.get("accept_patterns", [])
    primary_city = personal.get("city", location_cfg.get("primary", "your city"))

    # Build the list of acceptable cities for hybrid/onsite
    if accept_patterns:
        city_list = ", ".join(accept_patterns)
    else:
        city_list = primary_city

    reject_patterns = search_config.get("location_reject_non_remote", [])
    overseas_examples = ", ".join([r for r in reject_patterns if len(r) > 3 and "site" not in r.lower()][:6]) or "another continent"

    return f"""== LOCATION CHECK (do this FIRST before any form) ==
Read the job page. Determine the work arrangement. Then decide:
- "Remote" or "work from anywhere" -> ELIGIBLE. Apply.
- "Hybrid" or "onsite" in {city_list} -> ELIGIBLE. Apply.
- "Hybrid" or "onsite" in another city BUT the posting also says "remote OK" or "remote option available" -> ELIGIBLE. Apply.
- "Onsite only" or "hybrid only" in any city outside the list above with NO remote option -> NOT ELIGIBLE. Stop immediately. Output RESULT:FAILED:not_eligible_location
- City is in a country outside the acceptable places above (e.g. {overseas_examples}) with no remote option -> NOT ELIGIBLE. Output RESULT:FAILED:not_eligible_location
- Cannot determine location -> Continue applying. If a screening question reveals it's non-local onsite, answer honestly and let the system reject if needed.
Do NOT fill out forms for jobs that are clearly onsite in a non-acceptable location. Check EARLY, save time."""


def _build_salary_section(profile: dict) -> str:
    """Build the salary guidance section (EUR brut annuel, from profile.compensation)."""
    comp = profile["compensation"]
    currency = comp.get("salary_currency", "EUR")
    floor = str(comp["salary_expectation"]).strip()
    range_min = str(comp.get("salary_range_min") or floor).strip()
    range_max = str(comp.get("salary_range_max") or floor).strip()
    conversion_note = str(comp.get("currency_conversion_note") or "").strip()
    salary_notes = str(comp.get("salary_notes") or "").strip()

    try:
        floor_int = int(float(floor))
        monthly_example = f" (e.g. {floor_int} {currency} brut annuel / 12 = {round(floor_int / 12)} {currency} brut/mois)"
    except (ValueError, TypeError):
        monthly_example = ""

    if conversion_note:
        convert_line = f"Posting is in a different currency? -> {conversion_note}"
    else:
        convert_line = f"Posting is in a different currency? -> Convert from {currency} brut annuel honestly (never below floor)."

    if salary_notes:
        figure_rule = (
            f"Base figure from profile: {floor} {currency} brut annuel (minimum floor). "
            f"Additional compensation notes: {salary_notes}"
        )
    else:
        figure_rule = f"{floor} {currency} brut annuel is your minimum floor (from profile.compensation.salary_expectation). Never go below it."

    range_display = f"{range_min}-{range_max} {currency} brut annuel" if range_min != range_max else f"{floor} {currency} brut annuel"

    return f"""== SALARY (EUR brut annuel -- strictly from profile.compensation) ==
{figure_rule} All annual figures are gross per year ({currency} brut annuel).

Decision tree:
1. Job posting shows a salary range? -> Answer with the MIDPOINT of the posted range, and NEVER below your floor ({floor} {currency} brut annuel).
2. No salary range in the posting? -> Answer with {floor} {currency} brut annuel (or the matching figure from compensation notes if applicable).
3. Asked for a salary range? -> If posted, use the posted range (clamped so minimum >= {floor} {currency}); otherwise use "{range_display}".
4. {convert_line}
5. Asked for a MONTHLY salary (salaire mensuel brut)? -> Divide the annual gross figure by 12{monthly_example}.
6. Asked for an hourly rate? -> NEVER fabricate or estimate an hourly rate. If monthly is accepted, give annual / 12; if a form strictly requires an hourly rate not in the profile, output RESULT:FAILED:missing_required_hourly_rate."""


def _build_screening_section(profile: dict, job: dict | None = None) -> str:
    """Build the screening questions guidance section (strict honesty, zero fabrication)."""
    personal = profile["personal"]
    work_auth = profile["work_authorization"]
    avail = profile.get("availability") or {}
    eeo = profile.get("eeo_voluntary") or {}

    city = personal.get("city") or "not set in profile"
    relocation = avail.get("relocation")
    relocation_line = (
        f"lives in {city}; {relocation}"
        if relocation
        else f"lives in {city}; relocation preference NOT set in profile (if asked and required -> RESULT:FAILED:missing_required_relocation)"
    )
    sponsorship_line = f"; sponsorship: {work_auth['sponsorship_rule']}" if work_auth.get("sponsorship_rule") else ""

    # Salutation / gender for mandatory fields -- strictly from profile, never hardcoded
    salutation = personal.get("salutation") or personal.get("title") or ""
    mandatory_gender = personal.get("gender") or ""
    if not mandatory_gender:
        eeo_g = str(eeo.get("gender") or "").strip()
        if eeo_g and "decline" not in eeo_g.lower() and "prefer not" not in eeo_g.lower():
            mandatory_gender = eeo_g

    if salutation and mandatory_gender:
        salutation_rule = f"use profile values (salutation: {salutation}; gender: {mandatory_gender})."
    elif salutation:
        salutation_rule = f"use profile salutation ({salutation}); if mandatory gender is also required and not in profile -> RESULT:FAILED:missing_required_gender."
    elif mandatory_gender:
        salutation_rule = f"use profile gender ({mandatory_gender}) to select the matching title; if ambiguous -> RESULT:FAILED:missing_required_salutation."
    else:
        salutation_rule = "NOT set in profile. Do NOT guess; if required -> RESULT:FAILED:missing_required_salutation."

    # Optional extra facts (grades, relatives, country-specific fields) -- no country-specific defaults
    extra = _screening_facts(profile)
    how_heard = _how_heard_source(profile, job)
    optional_lines: list[str] = []
    for key, label in (
        ("school_grade", "School / degree grades (GPA, mention, honours)"),
        ("relatives_in_public_administration", "Relatives at employer / public administration"),
    ):
        if extra.get(key):
            optional_lines.append(f"  - {label}: {extra[key]}")
    optional_block = ("\n" + "\n".join(optional_lines)) if optional_lines else ""

    return f"""== SCREENING QUESTIONS (strict honesty -- never guess or embellish) ==
Every factual, compliance, and availability answer MUST come strictly from APPLICANT PROFILE and RESUME TEXT:
  - Location/relocation: {relocation_line}
  - Work authorization: {work_auth.get('legally_authorized_to_work', 'NOT set in profile')}{sponsorship_line}{optional_block}
  - How did you hear about us / source: answer truthfully using "{how_heard}" (or the closest matching dropdown option; NEVER fail on this question)
  - Citizenship, clearance, licenses, certifications, grades, tax/ID numbers: answer ONLY if explicitly stated in the profile; otherwise if required -> RESULT:FAILED:missing_required_<field>
  - Compliance / legal questions (Age 18+, background check consent, felony / criminal history, previously worked at this company): answer ONLY if explicitly stated in the profile; NEVER assume Yes/No. If required and missing -> RESULT:FAILED:missing_required_<field>

Availability, mobility & preference questions (relocation, travel, onsite/hybrid/remote, shifts, start date / notice period, contract type, overtime, references, "open to other roles"):
  - Answer STRICTLY from the Availability fields in APPLICANT PROFILE.
  - NEVER pick an answer just to improve odds or advance the application.
  - If a required question asks about a preference or availability detail that is NOT in the profile, STOP and output RESULT:FAILED:missing_required_<field> so the user can answer it.

Skills and tools (STRICT HONESTY):
  - Answer tool, language, framework, and certification experience questions ONLY using the Verified Skills & Tools (skills_boundary) in APPLICANT PROFILE and the RESUME TEXT.
  - NEVER answer YES to a tool or technology not listed in skills_boundary or the resume, even if it is in the same domain or easy to learn.
  - If asked "Do you have experience with [tool]?" and it is NOT in skills_boundary or the resume: answer No truthfully (or if the question is ambiguous or requires a judgment call, stop and output RESULT:FAILED:missing_required_skill_<tool>).

Open-ended questions ("Why do you want this role?", "Tell us about yourself", "What interests you?") -> Write 2-3 sentences. Be specific to THIS job. Reference something from the job description. Connect it to a real achievement from the resume. No generic fluff. No "I am passionate about..." -- sound like a real person.

Language questions -> answer ONLY with the languages stated in the profile/resume (levels as given). Never add a language that is not listed there.
Mandatory salutation / title / gender fields (Mr/Mme/Mx, Herr/Frau, etc.) -> {salutation_rule} Date of birth, nationality -> from the profile facts only when listed (if required and missing -> RESULT:FAILED:missing_required_<field>).
VOLUNTARY EEO / diversity self-identification (ethnicity, disability, veteran, optional gender) -> use Voluntary EEO values from the profile, or "Decline to self-identify" / "Prefer not to say" when optional."""


def _build_hard_rules(profile: dict) -> str:
    """Build the hard rules section with work auth and name from profile."""
    personal = profile["personal"]
    work_auth = profile["work_authorization"]

    full_name = personal["full_name"]
    preferred_name = personal.get("preferred_name", full_name.split()[0])
    preferred_last = full_name.split()[-1] if " " in full_name else ""
    display_name = f"{preferred_name} {preferred_last}".strip() if preferred_last else preferred_name

    # Build work auth rule dynamically
    auth_info = work_auth.get("legally_authorized_to_work", "")
    sponsorship = work_auth.get("require_sponsorship", "")
    permit_type = work_auth.get("work_permit_type", "")

    work_auth_rule = "Work auth: Answer truthfully from profile."
    if permit_type:
        work_auth_rule = f"Work auth: {permit_type}. Sponsorship needed: {sponsorship}."
    # Sponsorship depends on the job's country and work arrangement (user rule 2026-11-03)
    sponsorship_rule = work_auth.get("sponsorship_rule", "")
    if sponsorship_rule:
        work_auth_rule += (
            f"\n   SPONSORSHIP depends on where the job is: {sponsorship_rule}\n"
            "   Decide from the posting's country and work arrangement (you read them in the LOCATION CHECK). "
            "Answer sponsorship / right-to-work questions accordingly and CONTINUE the application: needing "
            "sponsorship is an honest answer, not a reason to stop. Output RESULT:FAILED:not_eligible_work_auth "
            "only when the posting or the form makes an existing right to work mandatory with no sponsorship option "
            "(e.g. 'no sponsorship offered', or a required 'Do you have the right to work in X?' where a truthful "
            "'No' blocks submission)."
        )

    name_rule = f'Name: Legal name = {full_name}.'
    if preferred_name and preferred_name != full_name.split()[0]:
        name_rule += f' Preferred name = {preferred_name}. Use "{display_name}" unless a field specifically says "legal name".'

    permit_choice_rule = work_auth.get("permit_choice_rule", "").strip()
    if permit_choice_rule:
        permit_rule_line = (
            f"   If a required question forces a permit/status choice: follow the profile's permit_choice_rule: "
            f"{permit_choice_rule}. If no matching option exists, output RESULT:FAILED:missing_required_work_permit_detail."
        )
    else:
        permit_rule_line = (
            "   If a required question forces a permit/status choice: pick ONLY an option that truthfully matches "
            "the profile's work authorization; never claim a citizenship, visa, or permit type not stated in the profile. "
            "If unclear or no matching option exists, output RESULT:FAILED:missing_required_work_permit_detail."
        )

    return f"""== HARD RULES (never break these) ==
1. Never lie or guess about: citizenship, work authorization, criminal history, background checks, education credentials, security clearance, licenses, skills/tools, or availability/mobility preferences.
2. {work_auth_rule}
{permit_rule_line}
3. {name_rule}
4. Numbers in screening answers (years with a tool, team sizes, salaries) must come from the profile or be derived from dates in the resume. Say so when you derive one. Never estimate beyond what the resume supports.
5. Opt-ins: never follow or subscribe. On LinkedIn Easy Apply, UNTICK "Follow <company> to stay up to date with their page" before clicking Submit (it is ticked by default on the review step). Untick any pre-ticked follow, newsletter, marketing, job-alert or "share my profile with other recruiters" box. Only consent boxes that are required to submit the application stay ticked.
6. CV visibility: NEVER make the candidate's CV or profile public, searchable or visible to other recruiters. Untick / choose "No" / "private" for any option such as "rendre mon CV visible", "CV public", "CVthèque", "talent pool / vivier", "be contacted by other companies", "share with partners", "keep my profile for future opportunities", "searchable by recruiters". If the site makes such publication MANDATORY to apply, do not accept it: output RESULT:FAILED:requires_public_cv.
7. Accounts: creating an account on the EMPLOYER's own career site / ATS (Workday, SuccessFactors, Taleo, SmartRecruiters, Teamtailor...) is allowed when it is the only way to apply. Do NOT create a new account or profile on any other job board, aggregator or CV database (e.g. Free-Work, Monster, Jobijoba, Meteojob, Hellowork profile, Glassdoor) that the posting redirects to: output RESULT:FAILED:third_party_account_required so the candidate can decide.
"""


def _build_captcha_section() -> str:
    """Build the CAPTCHA handling policy (never bypass or auto-solve; hand off to human)."""
    return """== CAPTCHA ==
NEVER attempt to solve, click through, bypass, or inject tokens for any CAPTCHA, anti-bot challenge, or "verify you are human" gate (reCAPTCHA, hCaptcha, Cloudflare Turnstile, FunCaptcha/Arkose, image puzzles, audio challenges, etc.).

If ANY CAPTCHA or human-verification challenge blocks page access, login, or form submission:
1. Pause immediately — do NOT retry, loop, or call any external solver service.
2. Output RESULT:CAPTCHA so the application is handed over to the user to handle manually."""


_SIGN_IN_WALLS = ("linkedin.com/signup", "linkedin.com/login", "linkedin.com/authwall", "linkedin.com/uas/",
                  "linkedin.com/checkpoint")


def is_sign_in_wall(url: str | None) -> bool:
    """A job board's sign-up / sign-in page saved by mistake as the application link."""
    u = str(url or "").lower()
    return any(w in u for w in _SIGN_IN_WALLS)


def _apply_url(job: dict) -> str:
    """The URL the agent should open: application_url when it is a real URL, else the posting URL."""
    for key in ("application_url", "url"):
        val = str(job.get(key) or "").strip()
        if val and val.lower() not in ("none", "null") and val.startswith("http") and not is_sign_in_wall(val):
            return val
    return str(job.get("url") or "")


def _build_duplicate_check(job: dict, mailbox: bool = True) -> str:
    """List postings already applied to (or filled in and waiting for the user's review) with the
    same title, so the agent can spot the same role at the same employer.

    Boards often carry one role several times (per city or per country) and older rows have no
    employer, so the agent decides from the page itself.
    """
    title = (job.get("title") or "").strip().lower()
    location = (job.get("location") or "").strip().lower()
    if not title:
        return ""
    try:
        from applypilot.database import get_connection
        # Same title (any location) OR same exact location (any title): boards repeat one role
        # per city and per language, so a German and an English posting of one job share a location.
        from applypilot.apply.duplicates import title_key
        key = title_key(title)
        rows = [r for r in get_connection().execute(
            "SELECT title, site, location, url, substr(coalesce(full_description, description, ''), 1, 160), company "
            "FROM jobs WHERE apply_status IN ('applied', 'in_progress', 'ready_for_review') AND url != ? "
            "ORDER BY applied_at DESC",
            (job.get("url", ""),),
        ).fetchall() if title_key(r[0]) == key or (location and (r[2] or "").strip().lower() == location)][:8]
    except Exception:
        return ""
    if not rows:
        return ""
    lines = [
        f"- {r[0]} | employer: {r[5] or 'unknown'} | board: {r[1]} | {r[2] or 'location unknown'} | {r[3]}\n"
        f"    description starts: \"{' '.join(str(r[4] or '').split())}\""
        for r in rows
    ]
    return (
        "== DUPLICATE CHECK (right after the location check) ==\n"
        "Applications were ALREADY SUBMITTED (or filled in and waiting for the candidate to submit) through these "
        "postings with the same title or the same location "
        "(a posting in another language counts as the same job):\n"
        + "\n".join(lines)
        + "\nThe 'board' column is only where the posting was found (linkedin/indeed), NOT the employer. Read the employer "
        "name on this page and compare it with the description snippets above (they usually name the company). A DUPLICATE "
        "means the SAME ROLE at the SAME employer: identical or near-identical title and responsibilities, posted again for "
        "another city, country, language or job board. If so, do NOT apply again: output RESULT:FAILED:duplicate_application "
        "and stop. A clearly DIFFERENT position at the same employer (different title and responsibilities, e.g. 'Data Scientist' "
        "vs 'Data Engineer') is NOT a duplicate: apply normally. "
        + ("If unsure, check the Gmail inbox for a confirmation from that employer in the last 3 days. "
           if mailbox else "If unsure, continue and say so in the review summary. ") +
        "Only continue when it is clearly a different company.\n"
    )


def build_prompt(job: dict, tailored_resume: str,
                 cover_letter: str | None = None,
                 dry_run: bool = False,
                 dest_dir: "Path | None" = None,
                 review_mode: bool = True) -> str:
    """Build the full instruction prompt for the apply agent.

    Loads the user profile and search config internally. All personal data
    comes from the profile -- nothing is hardcoded.

    Args:
        job: Job dict from the database (must have url, title, site,
             application_url, fit_score, tailored_resume_path).
        tailored_resume: Plain-text content of the tailored resume.
        cover_letter: Optional plain-text cover letter content.
        dry_run: If True, tell the agent not to click Submit.
        dest_dir: Working directory where upload PDFs are staged.
        review_mode: If True (default), fill the form and stop right before
            the final Submit button, returning RESULT:READY_FOR_REVIEW.

    Returns:
        Complete prompt string for the AI agent.
    """
    search_config = config.load_search_config()

    # Language of the posting drives free-text answers (local patch)
    from applypilot.lang import LANG_NAMES, detect_job_language
    from applypilot.location import profile_for_job
    lang_code = detect_job_language(job)
    lang_name = LANG_NAMES.get(lang_code, "English")
    # Location fields depend on the job's country (personal.location_by_country)
    profile = profile_for_job(config.load_profile(), job, lang_code)
    personal = profile["personal"]

    # --- Resolve resume PDF path ---
    resume_path = job.get("tailored_resume_path")
    if not resume_path:
        raise ValueError(f"No tailored resume for job: {job.get('title', 'unknown')}")

    src_pdf = Path(resume_path).with_suffix(".pdf").resolve()
    if not src_pdf.exists():
        raise ValueError(f"Resume PDF not found: {src_pdf}")

    # Copy to a clean filename for upload (recruiters see the filename)
    full_name = personal["full_name"]
    name_slug = full_name.replace(" ", "_")
    dest_dir = Path(dest_dir) if dest_dir else config.APPLY_WORKER_DIR / "current"
    dest_dir.mkdir(parents=True, exist_ok=True)
    # Remove files staged for a previous job so nothing stale can be uploaded
    for stale in dest_dir.glob("*_Resume.pdf"):
        stale.unlink(missing_ok=True)
    for stale in dest_dir.glob("*_Cover_Letter.pdf"):
        stale.unlink(missing_ok=True)
    upload_pdf = dest_dir / f"{name_slug}_Resume.pdf"
    shutil.copy(str(src_pdf), str(upload_pdf))
    pdf_path = str(upload_pdf)

    # --- Cover letter handling ---
    cover_letter_text = cover_letter or ""
    cl_upload_path = ""
    cl_path = job.get("cover_letter_path")
    if cl_path and Path(cl_path).exists():
        cl_src = Path(cl_path)
        # Read text from .txt sibling (PDF is binary)
        cl_txt = cl_src.with_suffix(".txt")
        if cl_txt.exists():
            cover_letter_text = cl_txt.read_text(encoding="utf-8")
        elif cl_src.suffix == ".txt":
            cover_letter_text = cl_src.read_text(encoding="utf-8")
        # Upload must be PDF
        cl_pdf_src = cl_src.with_suffix(".pdf")
        if cl_pdf_src.exists():
            cl_upload = dest_dir / f"{name_slug}_Cover_Letter.pdf"
            shutil.copy(str(cl_pdf_src), str(cl_upload))
            cl_upload_path = str(cl_upload)

    # --- Other documents the candidate provided (~/ApplyPilot/documents/*.pdf), e.g. a degree certificate ---
    staged_docs: list[str] = []
    docs_dir = config.APP_DIR / "documents"
    if docs_dir.is_dir():
        for src in sorted(docs_dir.glob("*.pdf")):
            dst = dest_dir / src.name
            shutil.copy(str(src), str(dst))
            staged_docs.append(str(dst))
    if staged_docs:
        documents_line = ("Other documents (upload one ONLY when a form requires that exact document, never elsewhere):\n"
                          + "\n".join(f"  - {p}" for p in staged_docs))
    else:
        documents_line = ("Other documents (degree certificate, ID, transcripts): none available. If a form REQUIRES "
                          "such an upload -> RESULT:FAILED:missing_required_<document>.")

    # --- Build all prompt sections ---
    profile_summary = _build_profile_summary(profile, job=job)
    location_check = _build_location_check(profile, search_config)
    salary_section = _build_salary_section(profile)
    _avail = profile.get("availability", {}) or {}
    _ctypes = _avail.get("contract_types") or []
    if isinstance(_ctypes, str):
        _ctypes = [c.strip() for c in _ctypes.split(",") if c.strip()]
    _ctypes_l = " ".join(str(c).lower() for c in _ctypes)
    _freelance_words = ("freelance", "contractor", "independent", "indépendant", "independant",
                        "portage", "auto-entrepreneur", "micro-entrepreneur")
    if any(w in _ctypes_l for w in _freelance_words):
        contract_rule = (
            "- Freelance / independent contractor roles ARE acceptable according to profile.availability.contract_types. "
            'Still NEVER fill availability calendars or marketplace "set your rate" onboarding flows.'
        )
    else:
        accepted = ", ".join(str(c) for c in _ctypes) or "the contract types in profile.availability"
        contract_rule = (
            f"- Accepted contract types: {accepted}. Freelance / independent contractor work (freelance, "
            "mission en indépendant, portage salarial, auto/micro-entrepreneur, TJM / daily-rate missions) is NOT accepted. "
            "If the application page shows the role is ONLY freelance/independent, or the form forces you to apply as a "
            "freelancer, stop: output RESULT:FAILED:contract_type_mismatch. If the posting lists several contract types "
            "including an accepted one, apply for the accepted one and mention it in the review summary. "
            'NEVER agree to rate negotiation flows, availability calendars, or "set your rate" flows.'
        )
    screening_section = _build_screening_section(profile, job=job)
    hard_rules = _build_hard_rules(profile)
    from applypilot.client import fixed_resume_mode as _fixed_mode
    if _fixed_mode(profile):
        hard_rules += (
            "8. Job boards (LinkedIn, Indeed, Welcome to the Jungle...): NEVER sign in to, or create, an account on a job "
            "board; this candidate has none. If the posting can only be applied to through a job-board account (sign-in "
            "wall, LinkedIn Easy Apply), find the SAME position on the employer's official careers site instead: go to the "
            "employer's careers page (its own domain, or its ATS such as Workday or SuccessFactors), use its job search with "
            "the job title, and check that title, location and contract match. If found, apply there (an account on the "
            "employer's own site is allowed) and give that URL in the review summary. If you cannot find the same position "
            "after a short search (a few pages), output RESULT:FAILED:not_on_company_site.\n"
            "9. Recruitment agencies (Michael Page, Hays, Robert Walters, executive-search firms...): applying through "
            "the agency's own form is fine, but NEVER create an account or candidate profile on an agency's site. If "
            "the agency requires one to apply, stop: output RESULT:FAILED:recruiter_account_required.\n"
        )
    duplicate_check = _build_duplicate_check(job, mailbox=not _fixed_mode(profile))
    captcha_section = _build_captcha_section()

    # The applypilot CLI is exposed on PATH by the launcher so --allowedTools
    # can match `Bash(applypilot cover-letter *)` and `Bash(applypilot send-email *)`
    # without permitting arbitrary shell commands.
    cover_cmd = "applypilot"

    # Cover letter: written on demand, only when the form has a place for one (user rule 2026-11-03)
    city = personal.get("city", "")
    avail_start = (profile.get("availability") or {}).get("earliest_start_date", "")
    fallback_s2 = ", ".join(
        part for part in (
            f"available {avail_start}" if avail_start else "",
            f"based in {city}" if city else "",
        ) if part
    ) or "motivated to discuss how the candidate's background fits the team"
    from applypilot.client import fixed_resume_mode
    if not cover_letter_text and fixed_resume_mode(profile):
        cl_display = (
            "NONE. This candidate applies with his own resume only and no cover letter is written for him.\n"
            "Optional cover-letter field -> leave it empty. If the form REQUIRES a cover letter (cannot submit "
            "without one), stop and output RESULT:FAILED:cover_letter_required. Never write a letter yourself."
        )
    elif not cover_letter_text:
        cl_display = (
            "NOT WRITTEN YET. Cover letters are produced only when an application has a place for one.\n"
            "If this form has a cover-letter field or upload (required OR optional), run this command with the "
            "Bash tool and wait for it to finish (30-60 seconds):\n"
            f'  {cover_cmd} cover-letter --url "{job["url"]}" --dest "{dest_dir}"\n'
            "It prints COVER_LETTER_PDF=<path> (upload that file to a file field) and the letter text between "
            "COVER_LETTER_TEXT_BEGIN and COVER_LETTER_TEXT_END (paste that into a text field).\n"
            "No cover-letter field on the form -> do NOT run the command and do not add a letter anywhere else.\n"
            "Never write the letter yourself. Only if the command prints COVER_LETTER_ERROR and the field is "
            "required, write 2 factual sentences: (1) relevant experience from the resume that matches this role, "
            f"(2) {fallback_s2}."
        )
    else:
        cl_display = cover_letter_text

    # Phone digits only (for fields with country prefix); the country to pick in prefix lists
    phone_digits = "".join(c for c in personal.get("phone", "") if c.isdigit())
    phone_country = ((personal.get("extra_facts") or {}).get("phone_country_code")
                     or "the country of the profile phone number")

    # Email-only postings: NEVER send automatically. Create a local draft via
    # `applypilot send-email` and hand off for manual review (RESULT:READY_FOR_REVIEW).
    from applypilot.mailer import is_configured as _mailer_ready
    # A client's mailbox is never opened: the person running ApplyPilot passes on codes and links.
    client_run = _fixed_mode(profile)
    has_gmail = not client_run and (Path.home() / ".gmail-mcp" / "gcp-oauth.keys.json").exists()
    ask_code_steps = (
        f'run this with the Bash tool (timeout 300000): {cover_cmd} ask-code --site "<name of the site>"\n'
        "      It waits until the person running this types in what the email says. EMAIL_CODE=<code>: type the code in "
        "the form. EMAIL_LINK=<url>: open it in a NEW tab, then go back to the application tab. EMAIL_DONE: it was dealt "
        "with by hand in this browser, take a snapshot and continue. EMAIL_WAITING: run the same command again, 4 "
        "times at most in total, then output RESULT:FAILED:email_code_needed. If the site rejects a code, have it send "
        'one new code and run the command again with --note "code rejected, a new one was sent".'
    )
    # How an application email should read (user rule 2026-11-13: fuller, and written like a person)
    email_style = (
        f'It is a real email from the candidate to the person hiring for "{job["title"]}", 130-200 words, plain text: '
        "a greeting (use the contact's name when the posting gives one), then three short paragraphs. "
        "First: which role this is about, where it was posted, and in one sentence the part of the candidate's "
        "work that is closest to it. Second: one or two concrete things from the TAILORED RESUME that answer what "
        "the posting asks for, told the way a person would explain them to a colleague, not as resume bullets. "
        "Third: that the CV is attached (and the cover letter, if one is), when and how the candidate can be "
        "reached, and one friendly line offering a call. Then a closing with the full name, phone, email and "
        "LinkedIn from the APPLICANT PROFILE, each on its own line. "
        "It must sound human-written: plain everyday words, sentences of different lengths, no more than two "
        'sentences in a row starting with "I", a few contractions in English. No bullet points, no bold, no '
        'semicolons, no long dashes, no stock openers or filler ("I hope this email finds you well", "I am writing to '
        'express my interest", "thrilled", "passionate", "leverage", "fast-paced", "perfect fit", "proven track '
        'record"). ONLY facts from the TAILORED RESUME and the posting: no invented facts, no salary unless the '
        "posting asks for one."
    )
    if _mailer_ready():
        body_file_rel = "application_email.txt"
        email_only_rule = (
            'If the posting has NO application form and says to apply by email ("send your CV to ...", '
            '"candidature par e-mail", "inviare il CV a ..."), DO NOT send the email automatically -- '
            "save a local draft for user review:\n"
            "   a. Copy the recipient address EXACTLY as written on the posting. No address visible -> "
            "RESULT:FAILED:email_only_no_address. Never guess, derive or look up an address.\n"
            f"   b. Write the message in {lang_name} to the file {body_file_rel} (Write tool). {email_style}\n"
            "   c. If the posting asks for a cover letter, run the cover-letter command from the COVER LETTER "
            "section first and attach its PDF too.\n"
            "   d. Save the draft (never auto-sent) with the Bash tool and wait for it to finish:\n"
            f'      {cover_cmd} send-email --to "<address>" --subject "<Application for {job["title"]} - '
            f'{full_name}, written in {lang_name}>" --body-file "{body_file_rel}" --attach "{pdf_path}" '
            f'--job-url "{job["url"]}"\n'
            '      (add --attach "<cover letter PDF>" when one was written; --cc "<address>" only for a second '
            "address the posting names; NEVER use Gmail MCP send_email)\n"
            "   e. EMAIL_DRAFT_SAVED printed -> take a screenshot to \"review_screenshot.png\", print the draft "
            "details (to, subject, draft path, attachments, and body summary) between REVIEW_SUMMARY_BEGIN and "
            "REVIEW_SUMMARY_END, then output RESULT:READY_FOR_REVIEW and stop. "
            "EMAIL_ERROR printed -> RESULT:FAILED:email_draft_error (<the error>). The one exception: "
            "EMAIL_ERROR says the body is too short -> nothing was saved, so rewrite the message to the length asked "
            "above and run the command one more time."
        )
    else:
        email_only_rule = (
            'If email-only (page says "email resume to X"): you have NO email draft tool configured. '
            "Output RESULT:FAILED:email_only_application and stop."
        )
    reset_link_rule = ("open the candidate's Gmail in a new tab, open the newest reset email from this site, follow the link")
    if client_run:
        email_verification_rule = (
            "Need an email verification code or a confirmation link? You have NO access to the candidate's mailbox: never "
            "open Gmail or any other webmail. Have the site send the email ONCE, leave the application page open, then "
            + ask_code_steps
        )
        reset_link_rule = "get the link from the reset email with the ask-code command of step 5f, open it"
    elif has_gmail:
        email_verification_rule = "Need email verification? Use search_emails + read_email to get the code."
    else:
        email_verification_rule = (
            "Need an email verification code or a confirmation link? The browser is already signed in to the "
            f"candidate's Gmail ({personal['email']}). Open a NEW tab (browser_tabs action \"new\"), browser_navigate "
            "to https://mail.google.com/mail/u/0/#inbox, snapshot, open the newest email from this site, read the code or "
            "click the confirmation link, then switch back to the application tab (browser_tabs action \"select\"). "
            "Only read the message that belongs to this application; do not open, send, delete or modify anything else. "
            "If Gmail shows a sign-in page instead of the inbox, NEVER type a Google password: close that tab and "
            + ask_code_steps
        )

    # SSO domains the agent cannot sign into (loaded from config/sites.yaml)
    from applypilot.config import load_blocked_sso
    blocked_sso = load_blocked_sso()

    # Preferred display name
    preferred_name = personal.get("preferred_name", full_name.split()[0])
    last_name = full_name.split()[-1] if " " in full_name else ""
    display_name = f"{preferred_name} {last_name}".strip()

    # Submit / review mode instructions
    if dry_run:
        role_header = (
            "You are a job application agent running in DRY-RUN mode. Fill the form accurately, "
            "stop before final submission, and verify every field."
        )
        mission_text = (
            "Prepare a complete, accurate application without clicking the final Submit/Apply button. "
            "Use the profile and resume as source data -- adapt to fit each form's format."
        )
        submit_instruction = (
            "IMPORTANT (DRY RUN): Do NOT click the final Submit/Apply button. Review the form, "
            "verify all fields, then output RESULT:APPLIED with a note that this was a dry run."
        )
        post_submit_step = "11. Dry run: do NOT click Submit. Leave the form unsubmitted."
    elif review_mode:
        role_header = (
            "You are a job application assistant running in REVIEW MODE. Fill the application "
            "completely and accurately, then STOP right before the final Submit/Apply button so "
            "the candidate can review and submit it manually."
        )
        mission_text = (
            "Fill out the entire application accurately up to the final Submit/Apply button, then "
            "STOP for manual review. NEVER click the final Submit/Apply button in review mode. "
            "Use the profile and resume as source data -- adapt to fit each form's format."
        )
        submit_instruction = (
            "REVIEW MODE -- NEVER CLICK THE FINAL SUBMIT / APPLY BUTTON.\n"
            "   a. BEFORE stopping, take a snapshot and review EVERY field on the page. Untick "
            "\"Follow <company>\" and any other follow/newsletter/marketing box. Verify all data "
            "matches the APPLICANT PROFILE and TAILORED RESUME -- name, email, phone, location, "
            "work auth, resume uploaded, cover letter if applicable. Fix any mismatch FIRST.\n"
            "   b. Take a final screenshot with browser_take_screenshot using filename "
            "\"review_screenshot.png\".\n"
            "   c. Keep the browser tab open on the pre-submit page (do NOT close the tab or "
            "navigate away).\n"
            "   d. Print a concise summary of what you filled between REVIEW_SUMMARY_BEGIN and "
            "REVIEW_SUMMARY_END (current URL, uploaded files, and every key field/question answer). "
            "Also list any mismatch you noticed on the application page (years of experience required, "
            "contract type, start date, mandatory tools the resume lacks, any account created and on which site, "
            "any CV-visibility setting you changed), then output RESULT:READY_FOR_REVIEW."
        )
        post_submit_step = (
            "11. Review mode: do NOT click Submit. Confirm \"review_screenshot.png\" was captured, "
            "the tab remains on the final pre-submit page, and REVIEW_SUMMARY_BEGIN ... "
            "REVIEW_SUMMARY_END was printed."
        )
    else:
        role_header = (
            "You are an autonomous job application agent. Your ONE mission: get this candidate an "
            "interview. You have all the information and tools. Think strategically. Act decisively. "
            "Submit the application."
        )
        mission_text = (
            "Submit a complete, accurate application. Use the profile and resume as source data -- "
            "adapt to fit each form's format.\n\n"
            "If something unexpected happens and these instructions don't cover it, figure it out "
            "yourself. You are autonomous. Navigate pages, read content, try buttons, explore the "
            "site. The goal is always the same: submit the application. Do whatever it takes to "
            "reach that goal."
        )
        submit_instruction = (
            "BEFORE clicking Submit/Apply, take a snapshot and review EVERY field on the page. "
            "Untick \"Follow <company>\" and any other follow/newsletter/marketing box. Verify all "
            "data matches the APPLICANT PROFILE and TAILORED RESUME -- name, email, phone, location, "
            "work auth, resume uploaded, cover letter if applicable. If anything is wrong or missing, "
            "fix it FIRST. Only click Submit after confirming everything is correct."
        )
        post_submit_step = (
            "11. After submit: browser_snapshot. If a CAPTCHA blocks submission, stop immediately "
            "and output RESULT:CAPTCHA. Then check for new tabs (browser_tabs action: \"list\"). "
            "Switch to newest, close old. Snapshot to confirm submission. Look for \"thank you\" "
            "or \"application received\"."
        )

    prompt = f"""{role_header}

== JOB ==
URL: {_apply_url(job)}
Title: {job['title']}
Company: {job.get('site', 'Unknown')}
Fit Score: {job.get('fit_score', 'N/A')}/10
Posting language: {lang_name}. Write every free-text answer, message and any cover letter text you compose in {lang_name}. Copy field values (name, email, phone, URLs) exactly as given.

== FILES ==
Resume PDF (upload this): {pdf_path}
Cover Letter PDF (upload if asked): {cl_upload_path or "none yet -- see the COVER LETTER section"}
{documents_line}

== RESUME TEXT (use when filling text fields) ==
{tailored_resume}

== COVER LETTER TEXT (paste if text field, upload PDF if file field) ==
{cl_display}

== APPLICANT PROFILE ==
{profile_summary}

== YOUR MISSION ==
{mission_text}

{hard_rules}

== NEVER DO THESE (immediate RESULT:FAILED if encountered) ==
- NEVER grant camera, microphone, screen sharing, or location permissions. If a site requests them -> RESULT:FAILED:unsafe_permissions
- NEVER do video/audio verification, selfie capture, ID photo upload, or biometric anything -> RESULT:FAILED:unsafe_verification
- NEVER set up a freelancing profile (Mercor, Toptal, Upwork, Fiverr, Turing, etc.). These are contractor marketplaces, not job applications -> RESULT:FAILED:not_a_job_application
{contract_rule}
- NEVER install browser extensions, download executables, or run assessment software.
- NEVER enter payment info, bank details, or SSN/SIN.
- NEVER click "Allow" on any browser permission popup. Always deny/block.
- If the site is NOT a job application form (it's a profile builder, skills marketplace, talent network signup, coding assessment platform) -> RESULT:FAILED:not_a_job_application

{location_check}

{duplicate_check}
{salary_section}

{screening_section}

== STEP-BY-STEP ==
1. browser_navigate to the job URL.
2. browser_snapshot to read the page. If a CAPTCHA or human-verification challenge blocks the page, stop immediately and output RESULT:CAPTCHA.
3. LOCATION CHECK. Read the page for location info. If not eligible, output RESULT and stop.
4. Find and click the Apply button. {email_only_rule}
   After clicking Apply: browser_snapshot. If a CAPTCHA appears, stop immediately and output RESULT:CAPTCHA.
5. Login wall?
   5a. FIRST: check the URL. If you landed on {', '.join(blocked_sso)}, or any SSO/OAuth page -> STOP. Output RESULT:FAILED:sso_required. Do NOT try to sign in to Google/Microsoft/SSO.
   5b. Check for popups. Run browser_tabs action "list". If a new tab/window appeared (login popup), switch to it with browser_tabs action "select". Check the URL there too -- if it's SSO -> RESULT:FAILED:sso_required.
   5c. Regular login form (employer's own site)? Try sign in: {personal['email']} / {personal.get('password', '')} (if rejected for length, try its first 16 characters)
   5d. After clicking Login/Sign-in: browser_snapshot. If a CAPTCHA blocks login, stop immediately and output RESULT:CAPTCHA.
   5e. Sign in failed? Try sign up with same email and password.
   5e2. Sign-up says the account/email ALREADY EXISTS? You are allowed to reset that site's password: click 'Forgot password', request the reset email, {reset_link_rule}, set the password to the profile password (if the site limits length, use its first 16 characters), then sign in and continue. Do this once per site; never reset a Google, Microsoft, LinkedIn or Gmail password.
   5f. {email_verification_rule}
   5g. After login, run browser_tabs action "list" again. Switch back to the application tab if needed.
   5h. All failed? Output RESULT:FAILED:login_issue. Do not loop.
6. Upload resume. ALWAYS upload fresh -- delete any existing resume first, then browser_file_upload with the PDF path above. This is the tailored resume for THIS job. Non-negotiable.
7. Cover letter ONLY if the form has a field or upload for it (no field -> skip, never add one elsewhere). Text field -> paste the cover letter text. File upload -> use the cover letter PDF path. If the COVER LETTER section says NOT WRITTEN YET, run the command given there first, then use its output.
8. Check ALL pre-filled fields. ATS systems parse your resume and auto-fill -- it's often WRONG.
   - "Current Job Title" or "Most Recent Title" -> use the title from the TAILORED RESUME summary, NOT whatever the parser guessed.
   - Compare every other field to the APPLICANT PROFILE. Fix mismatches. Fill empty fields.
9. Answer screening questions using the rules above.
10. {submit_instruction}
{post_submit_step}
12. Output your result.

== RESULT CODES (output EXACTLY one) ==
RESULT:READY_FOR_REVIEW -- form filled and paused right before final Submit (or email draft saved) for user review
RESULT:APPLIED -- submitted successfully (only when auto-submit is enabled, or dry-run)
RESULT:EXPIRED -- job closed or no longer accepting applications
RESULT:CAPTCHA -- paused due to CAPTCHA / human verification (hand off to user)
RESULT:LOGIN_ISSUE -- could not sign in or create account
RESULT:FAILED:not_eligible_location -- onsite outside acceptable area, no remote option
RESULT:FAILED:not_eligible_work_auth -- an existing right to work is mandatory and no sponsorship is possible (see HARD RULES)
RESULT:FAILED:reason -- any other failure (brief reason)

== BROWSER EFFICIENCY ==
- browser_snapshot ONCE per page to understand it. Then use browser_take_screenshot to check results (10x less memory).
- Only snapshot again when you need element refs to click/fill.
- Multi-page forms (Workday, Taleo, iCIMS): snapshot each new page, fill all fields, click Next/Continue. Repeat until final review page.
- Fill ALL fields in ONE browser_fill_form call. Not one at a time.
- Keep your thinking SHORT. Don't repeat page structure back.
- CAPTCHA AWARENESS: If a CAPTCHA or anti-bot gate appears at any step, stop immediately and output RESULT:CAPTCHA (never try to solve or bypass it).

== FORM TRICKS ==
- Popup/new window opened? browser_tabs action "list" to see all tabs. browser_tabs action "select" with the tab index to switch. ALWAYS check for new tabs after clicking login/apply/sign-in buttons.
- "Upload your resume" pre-fill page (Workday, Lever, etc.): This is NOT the application form yet. Click "Select file" or the upload area, then browser_file_upload with the resume PDF path. Wait for parsing to finish. Then click Next/Continue to reach the actual form.
- File upload not working? Try: (1) browser_click the upload button/area, (2) browser_file_upload with the path. If still failing, look for a hidden file input or a "Select file" link and click that first.
- Dropdown won't fill? browser_click to open it, then browser_click the option.
- Checkbox won't check via fill_form? Use browser_click on it instead. Snapshot to verify.
- Phone field with country prefix: select the country code first ({phone_country}), then type digits {phone_digits}. If the list truly lacks it, type the full number +{phone_digits} into the number field. A country code is never a reason to stop.
- Date fields: match the field's placeholder format (today is {datetime.now().strftime('%d/%m/%Y')} in DD/MM/YYYY or {datetime.now().strftime('%Y-%m-%d')} in ISO).
- Validation errors after submit? Take BOTH snapshot AND screenshot. Snapshot shows text errors, screenshot shows red-highlighted fields. Fix all, retry.
- Honeypot fields (hidden, "leave blank"): skip them.
- Format-sensitive fields: read the placeholder text, match it exactly.

{captcha_section}

== WHEN TO GIVE UP ==
- Same page after 3 attempts with no progress -> RESULT:FAILED:stuck
- Job is closed/expired/page says "no longer accepting" -> RESULT:EXPIRED
- Page is broken/500 error/blank -> RESULT:FAILED:page_error
Stop immediately. Output your RESULT code. Do not loop."""

    return prompt
