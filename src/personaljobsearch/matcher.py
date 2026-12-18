"""
matcher.py - Scores, filters, and heuristically enriches each RawJob into a card-ready MatchedJob.

Heuristic extractors (used only as fallbacks when the upstream API omits structured data):
- infer_yoe_label():            Extracts `0+ YOE`, `0-2 YOE`, etc.
- infer_salary_text():          Extracts `$63k-$88k/yr` or `$21-$25/hr` from prose
- infer_work_mode():            Detects `Remote`, `Hybrid`, or `Onsite`
- infer_commitment():           Detects `Full Time`, `Internship`, `Co-op`, or `Multiple Commitments Available`
- infer_company_description():  Extracts a concise 1-sentence company overview from opening prose
- infer_qualifications_summary(): Pulls highest-signal sentences covering degree, YOE, stack, GPA, sponsorship, travel
- extract_display_skills():     Matches against the editable `display_skills` list in config.json
- format_relative_age():        Formats epoch timestamps into `1mo ago`, `3d ago`, or `1mo` durations
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import time
from typing import Any

from .sources import RawJob, format_salary_bounds
from .storage import JobStateRecord


@dataclass(slots=True)
class MatchedJob:
    """Fully enriched job card object passed directly to Jinja2."""
    job_id: str
    url: str
    apply_url: str
    title: str
    company: str
    company_initials: str
    location: str
    source: str
    score: int
    reasons: list[str]
    description: str
    posted_at: float | None = None
    posted_age_text: str = "Posted date N/A"
    salary_text: str | None = None
    work_mode: str | None = None
    commitment: str | None = None
    company_description: str | None = None
    logo_url: str | None = None
    yoe_label: str | None = None
    qualifications_summary: str = ""
    skills: list[str] = None  # type: ignore[assignment]
    is_expired: bool = False
    status: str = "none"
    status_updated_at: float | None = None
    status_age_text: str | None = None
    journal_note: str = ""


# ---------------------------------------------------------------------------
# Relative Time Formatters
# ---------------------------------------------------------------------------

def format_relative_age(ts: float | None, *, with_ago: bool = True) -> str | None:
    """
    Convert a UTC Unix timestamp into compact relative text:
    - with_ago=True  -> '3d ago', '2w ago', '1mo ago'
    - with_ago=False -> '3d', '2w', '1mo' (used for 'In Saved 1mo' / 'In Applied 3d')
    """
    if ts is None:
        return None
    delta = max(0, int(time.time() - ts))
    if delta < 60:
        return "just now" if with_ago else "<1m"
    if delta < 3600:
        val = f"{delta // 60}m"
    elif delta < 86400:
        val = f"{delta // 3600}h"
    elif delta < 86400 * 30:
        val = f"{delta // 86400}d"
    elif delta < 86400 * 365:
        val = f"{delta // (86400 * 30)}mo"
    else:
        val = f"{delta // (86400 * 365)}y"
    return f"{val} ago" if with_ago else val


# ---------------------------------------------------------------------------
# Heuristic Metadata Extractors
# ---------------------------------------------------------------------------

_ANNUAL_RANGE_RE = re.compile(
    r"\$\s*(\d{2,3}(?:,\d{3})+|\d{2,3}\s*[kK])\s*(?:-|–|—|to)\s*\$?\s*(\d{2,3}(?:,\d{3})+|\d{2,3}\s*[kK])"
    r"(?:\s*(?:/|per\s+)?(?:yr|year|annually|annum))?",
    re.IGNORECASE,
)
_HOURLY_RANGE_RE = re.compile(
    r"\$\s*(\d{2,3}(?:\.\d{1,2})?)\s*(?:(?:-|–|—|to)\s*\$?\s*(\d{2,3}(?:\.\d{1,2})?))?"
    r"\s*(?:/\s*hr|/\s*hour|per\s+hour|hourly)",
    re.IGNORECASE,
)
_YOE_RANGE_RE = re.compile(
    r"\b(\d{1,2})\s*(?:\+|(?:-|–|to)\s*(\d{1,2}))\s*\+?\s*(?:years?|yrs?)(?:\s+of)?(?:\s+\w+){0,3}\s+experience\b",
    re.IGNORECASE,
)
_YOE_SHORT_RE = re.compile(r"\b(\d{1,2})\s*\+\s*(?:yoe|years?|yrs?)\b", re.IGNORECASE)


def _parse_money_token(token: str) -> float | None:
    cleaned = token.replace(",", "").strip().lower()
    if cleaned.endswith("k"):
        try:
            return float(cleaned[:-1]) * 1000.0
        except ValueError:
            return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def infer_salary_text(text: str) -> str | None:
    """Fallback regex to extract hourly or annual compensation ranges from description text."""
    if not text:
        return None

    m_hr = _HOURLY_RANGE_RE.search(text)
    if m_hr:
        low = _parse_money_token(m_hr.group(1))
        high = _parse_money_token(m_hr.group(2)) if m_hr.group(2) else None
        if low and 10 <= low <= 250:
            return format_salary_bounds(low, high, interval="hour")

    m_yr = _ANNUAL_RANGE_RE.search(text)
    if m_yr:
        low = _parse_money_token(m_yr.group(1))
        high = _parse_money_token(m_yr.group(2))
        if low and high and 25_000 <= low <= 800_000 and low <= high:
            return format_salary_bounds(low, high, interval="year")

    return None


def infer_yoe_label(title: str, description: str) -> str | None:
    """Extract a concise experience pill like `0+ YOE` or `1-3 YOE` from posting prose."""
    full = f"{title}\n{description}"
    m = _YOE_RANGE_RE.search(full)
    if m:
        low = int(m.group(1))
        high = int(m.group(2)) if m.group(2) else None
        if low <= 15:
            return f"{low}-{high} YOE" if high and high >= low else f"{low}+ YOE"

    m2 = _YOE_SHORT_RE.search(full)
    if m2 and int(m2.group(1)) <= 15:
        return f"{int(m2.group(1))}+ YOE"

    # Infer 0+ YOE for explicit new-grad / entry-level full-time roles (skip pure internships)
    lower_t = title.lower()
    if "intern" not in lower_t and "co-op" not in lower_t:
        if re.search(r"\b(?:entry[\s-]level|new grad|recent graduate|0\s*years)\b", full, re.IGNORECASE):
            return "0+ YOE"
    return None


def infer_work_mode(location: str, description: str) -> str | None:
    """Detect Remote / Hybrid / Onsite when the ATS API does not provide a workplaceType."""
    loc_l = location.lower()
    if "hybrid" in loc_l:
        return "Hybrid"
    if "remote" in loc_l:
        return "Remote"
    if "onsite" in loc_l or "on-site" in loc_l:
        return "Onsite"

    # Check the top portion of the description to avoid false hits in boilerplate footers
    head = description[:1800].lower()
    if re.search(r"\bhybrid\b", head):
        return "Hybrid"
    if re.search(r"\b(?:fully\s+remote|100%\s+remote|work\s+from\s+home)\b", head):
        return "Remote"
    if re.search(r"\b(?:on[\s-]site|in[\s-]office|in[\s-]person)\b", head):
        return "Onsite"
    return None


def infer_commitment(title: str, description: str) -> str | None:
    """Detect Full Time / Internship / Co-op / Part Time / Contract commitment badges."""
    head = f"{title}\n{description[:1500]}".lower()
    found: list[str] = []

    if re.search(r"\bfull[\s-]time\b", head):
        found.append("Full Time")
    if re.search(r"\bintern(?:ship)?\b|\bco[\s-]op\b", head):
        found.append("Internship")
    if re.search(r"\bpart[\s-]time\b", head):
        found.append("Part Time")
    if re.search(r"\bcontract(?:or)?\b", head) and "contractual" not in head:
        found.append("Contract")

    if len(found) >= 3:
        return "Multiple Commitments Available"
    if found:
        return ", ".join(found)
    return None


def make_company_initials(company: str) -> str:
    """Generate 1-2 uppercase initials for the square fallback monogram."""
    words = [w for w in re.split(r"[^A-Za-z0-9]+", company.strip()) if w]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[1][0]).upper()


def _split_sentences(text: str) -> list[str]:
    """Split cleaned text into readable sentences/bullet lines."""
    raw_chunks = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [" ".join(c.split()) for c in raw_chunks if len(" ".join(c.split())) >= 24]


def infer_company_description(company: str, description: str, max_len: int = 165) -> str | None:
    """
    Extract a short company overview sentence from the opening of the posting when
    `config.json` does not supply an explicit description override.
    """
    if not description:
        return None
    sentences = _split_sentences(description[:1400])
    comp_first = company.split()[0].lower() if company.strip() else ""

    # Prefer sentences introducing the company by name or "We are..."
    for s in sentences[:6]:
        sl = s.lower()
        if (comp_first and len(comp_first) >= 3 and comp_first in sl) or re.match(
            r"^(?:we are|founded in|as a leading|our firm|our company)\b", sl
        ):
            # Strip redundant leading "Company Name is " / "Company Name: "
            trimmed = re.sub(rf"^{re.escape(company)}\s*[:\-–]?\s*", "", s, flags=re.IGNORECASE).strip()
            cleaned = trimmed or s
            return cleaned if len(cleaned) <= max_len else cleaned[: max_len - 3].rstrip() + "..."

    if sentences:
        first = sentences[0]
        return first if len(first) <= max_len else first[: max_len - 3].rstrip() + "..."
    return None


_QUAL_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"\b(?:bachelor|master|bs|ba|ms|degree|pursuing|current student|recent graduate)\b", re.I), 5),
    (re.compile(r"\b(?:computer science|mathematics|statistics|data science|engineering|stem|quantitative)\b", re.I), 4),
    (re.compile(r"\b(?:\d+\+?\s*(?:-\s*\d+\s*)?years?|experience|proficiency|familiarity)\b", re.I), 3),
    (re.compile(r"\b(?:gpa|sponsorship|authorized to work|citizenship|travel|exam p|exam fm)\b", re.I), 4),
    (re.compile(r"\b(?:python|c#|\.net|sql|machine learning|algorithms|probability)\b", re.I), 2),
]


def infer_qualifications_summary(description: str, max_len: int = 260) -> str:
    """
    Build a compact qualifications summary by selecting the top-scoring requirement
    sentences (degree, YOE, core stack, GPA, work authorization, travel).
    """
    if not description:
        return "No description provided by feed."

    sentences = _split_sentences(description)
    scored: list[tuple[int, int, str]] = []

    for idx, sent in enumerate(sentences):
        # Skip boilerplate EEO/diversity/benefits sentences
        sl = sent.lower()
        if any(skip in sl for skip in ("equal opportunity", "accommodations", "dental", "401(k)", "privacy policy")):
            continue
        weight = sum(pts for pat, pts in _QUAL_PATTERNS if pat.search(sent))
        if weight > 0:
            scored.append((weight, idx, sent))

    if not scored:
        fallback = " ".join(sentences[:2])
        return fallback if len(fallback) <= max_len else fallback[: max_len - 3].rstrip() + "..."

    # Pick top 3 highest-signal sentences, then preserve their natural reading order
    top = sorted(scored, key=lambda item: (-item[0], item[1]))[:3]
    top_ordered = [s.rstrip(".;:") for _, _, s in sorted(top, key=lambda item: item[1])]
    combined = "; ".join(top_ordered)
    return combined if len(combined) <= max_len else combined[: max_len - 3].rstrip() + "..."


def extract_display_skills(full_text: str, config: dict[str, Any]) -> list[str]:
    """Detect languages, frameworks, and tools defined in `config.json -> display_skills`."""
    found: list[str] = []
    for item in config.get("display_skills", []):
        pattern = item["pattern"]
        # Case-sensitive match for single-letter `R`, case-insensitive for everything else
        flags = 0 if item["label"] == "R" else re.IGNORECASE
        if re.search(pattern, full_text, flags):
            found.append(item["label"])
    return found


def matches_location(
    job_location: str,
    location_filter: str,
    include_remote: bool,
    defaults: list[str],
) -> bool:
    """Check whether a posting matches the requested city/state or Remote preference."""
    loc = job_location.lower()
    if include_remote and "remote" in loc:
        return True
    if not location_filter.strip():
        return any(token in loc for token in defaults)

    primary_city = location_filter.split(",")[0].strip().lower()
    return primary_city in loc or location_filter.strip().lower() in loc


# ---------------------------------------------------------------------------
# Main Filter & Scoring Pipeline
# ---------------------------------------------------------------------------

def filter_and_score_jobs(
    jobs: list[RawJob],
    config: dict[str, Any],
    states: dict[str, JobStateRecord],
    track_id: str = "all",
    role_id: str = "all",
    entry_point_id: str = "all_entry",
    location_filter: str = "",
    include_remote: bool = True,
    min_score: int = 25,
    status_filter: str = "all",
    hide_expired: bool = False,
) -> list[MatchedJob]:
    """Filter, score, enrich, and merge SQLite tracking state for all candidate jobs."""
    tracks = config["tracks"]
    entry_cfg = config["entry_points"].get(entry_point_id, config["entry_points"]["all_entry"])
    senior_patterns = [re.compile(p, re.IGNORECASE) for p in config.get("senior_title_patterns", [])]
    entry_patterns = [re.compile(p, re.IGNORECASE) for p in entry_cfg.get("boost_patterns", [])]

    active_roles: list[tuple[str, str, list[str]]] = []
    for t_key, t_val in tracks.items():
        if track_id != "all" and t_key != track_id:
            continue
        for r_key, r_val in t_val["roles"].items():
            if role_id != "all" and r_key != role_id:
                continue
            active_roles.append((t_val["label"], r_val["label"], r_val["keywords"]))

    matched_results: list[MatchedJob] = []

    for job in jobs:
        state = states.get(job.job_id) or JobStateRecord(job_id=job.job_id)

        # Apply user status & expiration filters early
        if hide_expired and state.is_expired:
            continue
        if status_filter == "saved" and state.status != "saved":
            continue
        if status_filter == "applied" and state.status != "applied":
            continue
        if status_filter == "new" and state.status != "none":
            continue

        # Keep explicitly Saved/Applied jobs visible when filtering specifically by Saved/Applied
        bypass_strict_filters = status_filter in {"saved", "applied"}

        if not bypass_strict_filters and not matches_location(
            job.location, location_filter, include_remote, config.get("location_keywords", [])
        ):
            continue

        title_l = job.title.lower()
        full_text = f"{job.title}\n{job.description}"
        full_l = full_text.lower()

        if not bypass_strict_filters and entry_cfg.get("exclude_senior", False):
            if any(pat.search(title_l) for pat in senior_patterns):
                continue

        score = 0
        reasons: list[str] = []

        # 1. Track & Job Title Keyword Matching
        role_matched = False
        for _, role_label, keywords in active_roles:
            title_hits = [kw for kw in keywords if kw in title_l]
            desc_hits = [kw for kw in keywords if kw in full_l and kw not in title_hits]

            if title_hits or desc_hits:
                role_matched = True
                score += len(title_hits) * 24 + len(desc_hits) * 8
                hit_summary = ", ".join(f'"{k}"' for k in (title_hits + desc_hits)[:4])
                reasons.append(f"Role fit ({role_label}): matched {hit_summary}")

        if not bypass_strict_filters and (track_id != "all" or role_id != "all") and not role_matched:
            continue

        # 2. Entry Point Signals
        entry_hits: list[str] = []
        for pat in entry_patterns:
            m = pat.search(full_text)
            if m:
                entry_hits.append(m.group(0))

        if not bypass_strict_filters and entry_cfg.get("require_match", False) and not entry_hits:
            continue

        if entry_hits:
            score += 14
            unique_hits = list(dict.fromkeys(h.lower() for h in entry_hits))[:4]
            reasons.append(f"Entry point ({entry_cfg['label']}): detected {', '.join(unique_hits)}")

        # 3. Core Technical & Math Stack
        matched_core: list[str] = []
        for skill in config.get("core_skills", []):
            if re.search(skill["pattern"], full_text, re.IGNORECASE):
                score += int(skill["weight"])
                matched_core.append(skill["label"])

        if matched_core:
            reasons.append(f"Technical & math stack: {', '.join(matched_core)}")

        final_score = min(100, score)
        if not bypass_strict_filters and (final_score < min_score or not reasons):
            continue

        if not reasons:
            reasons.append(f"Displayed because status is '{state.status.title()}'")

        # 4. Card Metadata Inference (API structured fields take precedence over regex fallbacks)
        salary_text = job.salary_text or infer_salary_text(full_text)
        work_mode = job.work_mode or infer_work_mode(job.location, job.description)
        commitment = job.commitment or infer_commitment(job.title, job.description)
        yoe_label = infer_yoe_label(job.title, job.description)
        company_desc = job.company_description or infer_company_description(job.company, job.description)
        qualifications = infer_qualifications_summary(job.description)
        display_skills = extract_display_skills(full_text, config)

        posted_rel = format_relative_age(job.posted_at, with_ago=True)
        posted_age_text = f"Posted {posted_rel}" if posted_rel else "Posted date N/A"

        status_age_text = None
        if state.status in {"saved", "applied"} and state.status_updated_at:
            dur = format_relative_age(state.status_updated_at, with_ago=False)
            status_age_text = f"In {state.status.title()} {dur}"

        matched_results.append(
            MatchedJob(
                job_id=job.job_id,
                url=job.url,
                apply_url=job.apply_url or job.url,
                title=job.title,
                company=job.company,
                company_initials=make_company_initials(job.company),
                location=job.location or "Location not listed",
                source=job.source,
                score=final_score,
                reasons=reasons,
                description=job.description or "No full description available from this source.",
                posted_at=job.posted_at,
                posted_age_text=posted_age_text,
                salary_text=salary_text,
                work_mode=work_mode,
                commitment=commitment,
                company_description=company_desc,
                logo_url=job.logo_url,
                yoe_label=yoe_label,
                qualifications_summary=qualifications,
                skills=display_skills,
                is_expired=state.is_expired,
                status=state.status,
                status_updated_at=state.status_updated_at,
                status_age_text=status_age_text,
                journal_note=state.journal_note,
            )
        )

    # Sort live jobs ahead of expired jobs, then highest score first
    return sorted(matched_results, key=lambda j: (j.is_expired, -j.score))