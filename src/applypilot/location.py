"""Per-job candidate location (local patch).

The candidate can present a different home location per job country (e.g. one city
for French postings, another for the rest), always open to relocation. The base
resume header, the tailored resume header, the cover letter and the apply
agent's form answers all go through here.
"""

from __future__ import annotations

import copy
import re

from applypilot.lang import DEFAULT_LANG, detect_job_country

RELOCATION_TEXT = {
    "en": "Currently in {label}; open to relocation anywhere in Europe and to fully remote roles",
    "fr": "Actuellement à {label} ; ouvert à la mobilité partout en Europe et au télétravail",
    "it": "Attualmente a {label}; disponibile al trasferimento in tutta Europa e al lavoro da remoto",
}


def resolve_candidate_location(profile: dict, job: dict, lang: str = DEFAULT_LANG) -> dict:
    """Return {city, province_state, country, label, relocation} for this job."""
    personal = profile.get("personal", {})
    table = personal.get("location_by_country", {})
    country = detect_job_country(job)
    entry = table.get(country) if country else None
    if entry is None:
        entry = table.get("default") or {
            "city": personal.get("city", ""),
            "province_state": personal.get("province_state", ""),
            "country": personal.get("country", ""),
            "label": {},
        }
    labels = entry.get("label", {})
    label = labels.get(lang) or labels.get("en") or f"{entry.get('city', '')}, {entry.get('country', '')}".strip(", ")
    relocation = RELOCATION_TEXT.get(lang, RELOCATION_TEXT["en"]).format(label=label)
    return {
        "city": entry.get("city", ""),
        "province_state": entry.get("province_state", ""),
        "country": entry.get("country", ""),
        "label": label,
        "relocation": relocation,
        "country_code": country,
        "mention_arabic": country == "GULF",
    }


LANGUAGES_BASE: dict[str, str] = {}
ARABIC_NATIVE: dict[str, str] = {}


def _language_config(profile: dict | None = None) -> tuple[dict, dict]:
    """Language lines from profile.json ("languages"), empty when not configured."""
    try:
        if profile is None:
            from applypilot.config import load_profile
            profile = load_profile()
        cfg = (profile or {}).get("languages") or {}
        return (cfg.get("listed") or {}), (cfg.get("gulf_only") or {})
    except Exception:
        return {}, {}


def spoken_languages_for(location: dict, lang: str = DEFAULT_LANG, profile: dict | None = None) -> str:
    """Languages to present, in the resume's language; optional 'gulf_only' only when configured."""
    listed, gulf = _language_config(profile)
    base = listed.get(lang) or listed.get("en") or next(iter(listed.values()), "")
    extra = gulf.get(lang) or gulf.get("en") or ""
    if location.get("mention_arabic") and extra:
        return f"{base}, {extra}" if base else extra
    return base


def profile_for_job(profile: dict, job: dict, lang: str = DEFAULT_LANG) -> dict:
    """Deep copy of the profile with per-country location fields applied (without inventing facts)."""
    loc = resolve_candidate_location(profile, job, lang)
    p = copy.deepcopy(profile)
    p.setdefault("personal", {})
    p["personal"]["city"] = loc["city"]
    p["personal"]["province_state"] = loc["province_state"]
    p["personal"]["country"] = loc["country"]
    # Street address follows the per-country location; it is blank where no address is known,
    # so a form never mixes one country's city with another country's street.
    entry = (profile.get("personal", {}).get("location_by_country", {})
             .get(loc.get("country_code") or "default") or {})
    if "address" in entry:
        p["personal"]["address"] = entry.get("address", "")
        p["personal"]["postal_code"] = entry.get("postal_code", "")
    # Never overwrite or fabricate availability.relocation: keep strictly what profile.json says.
    spoken = spoken_languages_for(loc, lang=lang, profile=profile)
    if spoken:
        facts = p["personal"].setdefault("extra_facts", {})
        facts.setdefault(
            "languages",
            f"{spoken}; any other language not listed here: none",
        )
    return p


_CONTACT_LINE = re.compile(r"^(?P<loc>[^|\n]+?)\s*\|\s*(?P<rest>.*\+\d.*|.*@.*)$", re.M)


def localize_resume_header(text: str, label: str) -> str:
    """Replace the location segment of the base resume's contact line with `label`.

    The base CVs have a header line like "City, Country | +39 ... | email | linkedin".
    Only the first such line within the first six lines is touched.
    """
    lines = text.splitlines()
    for i, line in enumerate(lines[:6]):
        if "|" in line and ("@" in line or "+" in line):
            parts = [p.strip() for p in line.split("|")]
            if parts and "@" not in parts[0] and "+" not in parts[0]:
                parts[0] = label
                lines[i] = " | ".join(parts)
            break
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
