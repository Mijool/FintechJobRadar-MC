"""
matcher.py - Strict hard gates, city/state location matching, 100-point ranking,
and FilterStats telemetry for the top-right Search Console.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import time
from typing import Any

from .sources import (
    ParsedLocation,
    RawJob,
    SearchCriteria,
    US_STATE_ABBR_TO_NAME,
    format_salary_bounds,
)
from .storage import JobStateRecord


@dataclass(slots=True)
class FilterStats:
    """Tracks how many postings were considered and why non-matches were dropped."""
    considered: int = 0
    shown: int = 0
    dropped_status_or_expired: int = 0
    dropped_age: int = 0
    dropped_location: int = 0
    dropped_excluded_title: int = 0
    dropped_no_skills: int = 0
    dropped_yoe: int = 0
    dropped_min_score: int = 0

    def breakdown_lines(self) -> list[str]:
        """Return clean human-readable console lines omitting zero-count gates."""
        lines = [f"Considered {self.considered} total postings -> {self.shown} matched all criteria"]
        reasons = [
            (self.dropped_no_skills, "missing requested skills"),
            (self.dropped_yoe, "exceeded max experience / YOE"),
            (self.dropped_location, "outside selected city/state"),
            (self.dropped_excluded_title, "matched excluded title words"),
            (self.dropped_age, "older than selected date window"),
            (self.dropped_min_score, "below minimum match score"),
            (self.dropped_status_or_expired, "filtered by status / hide expired"),
        ]
        for count, label in reasons:
            if count > 0:
                lines.append(f"Filtered out {count}: {label}")
        return lines


@dataclass(slots=True)
class MatchedJob:
    job_id: str
    url: str
    apply_url: str
    title: str
    company: str
    location: str
    source: str
    score: int
    reasons: list[str]
    description: str
    posted_age_text: str
    salary_text: str | None
    yoe_label: str | None
    education_summary: str
    key_descriptors: str
    skills: list[str]
    is_expired: bool = False
    status: str = "none"
    status_age_text: str | None = None
    journal_note: str = ""


# ---------------------------------------------------------------------------
# Relative Age & Text Utilities
# ---------------------------------------------------------------------------

def format_relative_age(ts: float | None, *, with_ago: bool = True) -> str | None:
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


def _split_sentences(text: str) -> list[str]:
    chunks = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [" ".join(c.split()) for c in chunks if len(" ".join(c.split())) >= 22]


def _compile_skill_regex(term: str) -> re.Pattern[str]:
    escaped = re.escape(term.strip())
    flags = 0 if term.strip() == "R" else re.IGNORECASE
    return re.compile(rf"(?<!\w){escaped}(?!\w)", flags)


# ---------------------------------------------------------------------------
# City & Entire-State Location Matching
# ---------------------------------------------------------------------------

_ANY_STATE_ABBR_RE = re.compile(r"(?:,\s*|\b)(" + "|".join(US_STATE_ABBR_TO_NAME.keys()) + r")\b")


def _location_matches_state(job_location: str, state_name: str, state_abbr: str) -> bool:
    """
    Match full state name (case-insensitive) OR 2-letter postal code safely
    (uppercase word boundary or after a comma, so 'IN' / 'OR' never misfire on prose).
    """
    if state_name.lower() in job_location.lower():
        return True
    if re.search(rf"(?:,\s*|\b){re.escape(state_abbr)}\b", job_location):
        return True
    if re.search(rf",\s*{re.escape(state_abbr)}\b", job_location, re.IGNORECASE):
        return True
    return False


def _passes_location_gate(job_location: str, parsed_loc: ParsedLocation, include_remote: bool) -> bool:
    loc_l = job_location.lower()
    is_remote_job = "remote" in loc_l

    if parsed_loc.mode == "any":
        return True
    if parsed_loc.mode == "remote_only":
        return is_remote_job
    if include_remote and is_remote_job:
        return True

    if parsed_loc.mode == "state" and parsed_loc.state_name and parsed_loc.state_abbr:
        return _location_matches_state(job_location, parsed_loc.state_name, parsed_loc.state_abbr)

    if parsed_loc.mode == "city" and parsed_loc.city:
        if parsed_loc.city.lower() not in loc_l:
            return False
        # Prevent "Springfield, MO" matching "Springfield, IL" when a state was also specified
        if parsed_loc.state_name and parsed_loc.state_abbr:
            if _location_matches_state(job_location, parsed_loc.state_name, parsed_loc.state_abbr):
                return True
            found_abbrs = set(_ANY_STATE_ABBR_RE.findall(job_location))
            return not found_abbrs  # Allow if the job omitted a state code; reject if different state
        return True

    return True


# ---------------------------------------------------------------------------
# Heuristic Extractors (Pay, Strict YOE, Internship, Education, Descriptors)
# ---------------------------------------------------------------------------

_ANNUAL_RANGE_RE = re.compile(
    r"\$\s*(\d{2,3}(?:,\d{3})+|\d{2,3}\s*[kK])\s*(?:(?:-|–|—|to)\s*\$?\s*(\d{2,3}(?:,\d{3})+|\d{2,3}\s*[kK]))?"
    r"(?:\s*(?:/|per\s+)?(?:yr|year|annually|annum))?",
    re.IGNORECASE,
)
_HOURLY_RANGE_RE = re.compile(
    r"\$\s*(\d{2,3}(?:\.\d{1,2})?)\s*(?:(?:-|–|—|to)\s*\$?\s*(\d{2,3}(?:\.\d{1,2})?))?"
    r"\s*(?:/\s*hr|/\s*hour|per\s+hour|hourly)",
    re.IGNORECASE,
)

_YOE_PATTERNS = [
    re.compile(
        r"\b(\d{1,2})\s*(?:\+|(?:-|–|to)\s*(\d{1,2}))?\s*\+?\s*(?:years?|yrs?)"
        r"(?:\s+of)?(?:\s+[a-zA-Z0-9#+.\/-]+){0,4}\s+(?:experience|background|working|developing|engineering|coding)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:minimum(?:\s+of)?|at\s+least|requires?|with)\s+(\d{1,2})\s*(?:\+|(?:-|–|to)\s*(\d{1,2}))?\s*\+?\s*(?:years?|yrs?)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(\d{1,2})\s*\+\s*yoe\b", re.IGNORECASE),
]
_YOE_IGNORE_SENTENCE_RE = re.compile(
    r"\b(?:founded|in\s+business|company\s+history|heritage|for\s+over\s+\d+\s+years|4[\s-]year\s+degree|four[\s-]year\s+degree)\b",
    re.IGNORECASE,
)

_INTERN_TITLE_RE = re.compile(r"\b(?:intern|internship|co[\s-]?op)\b", re.IGNORECASE)
_INTERN_DESC_RE = re.compile(r"\b(?:intern|internship|co[\s-]?op|summer\s+202[6-9]\s+intern)\b", re.IGNORECASE)
_SENIOR_LEVEL_TITLE_RE = re.compile(r"\b(?:ii|iii|iv|mid[\s-]?level|experienced|senior|sr\.?|staff|principal)\b", re.IGNORECASE)
_COHORT_YEAR_RE = re.compile(r"\b(202[6-9]|2030)\b")

_EDU_RE = re.compile(
    r"\b(?:bachelor(?:'s)?|master(?:'s)?|b\.?s\.?|b\.?a\.?|m\.?s\.?|phd|degree|"
    r"pursuing|undergraduate|current student|recent graduate|computer science|"
    r"mathematics|applied math|statistics|data science|quantitative|engineering|stem)\b",
    re.IGNORECASE,
)
_DESCRIPTOR_RE = re.compile(
    r"\b(?:model(?:ing)?|pricing|backtest|risk|automat(?:e|ion)|pipeline|etl|"
    r"optimiz(?:e|ation)|simulat(?:e|ion)|forecast|analytics|trading|execution|"
    r"derivatives|actuarial|develop|design|build|research|deploy|analyze)\b",
    re.IGNORECASE,
)


def _parse_money_token(token: str) -> float | None:
    cleaned = token.replace("$", "").replace(",", "").strip().lower()
    if not cleaned:
        return None
    if cleaned.endswith("k"):
        try:
            return float(cleaned[:-1]) * 1000.0
        except ValueError:
            return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_user_pay_floor(raw: str) -> tuple[float | None, bool]:
    cleaned = raw.strip().lower()
    if not cleaned:
        return None, False
    explicit_hourly = "hr" in cleaned or "hour" in cleaned
    m = re.search(r"(\d+(?:,\d{3})*(?:\.\d+)?\s*k?)", cleaned)
    if not m:
        return None, False
    val = _parse_money_token(m.group(1))
    if val is None or val <= 0:
        return None, False
    return val, (explicit_hourly or val <= 250)


def infer_salary_info(job: RawJob, full_text: str) -> tuple[str | None, float | None, float | None, bool | None]:
    if job.salary_min or job.salary_max:
        text = job.salary_text
        is_hr = job.salary_is_hourly
        if not text:
            text, is_hr = format_salary_bounds(job.salary_min, job.salary_max, "hour" if is_hr else "year")
        return text, job.salary_min, job.salary_max, is_hr

    search_space = f"{job.salary_text or ''}\n{full_text}"

    m_hr = _HOURLY_RANGE_RE.search(search_space)
    if m_hr:
        low = _parse_money_token(m_hr.group(1))
        high = _parse_money_token(m_hr.group(2)) if m_hr.group(2) else None
        if low and 10 <= low <= 250:
            fmt, _ = format_salary_bounds(low, high, "hour")
            return fmt, low, high, True

    m_yr = _ANNUAL_RANGE_RE.search(search_space)
    if m_yr:
        low = _parse_money_token(m_yr.group(1))
        high = _parse_money_token(m_yr.group(2)) if m_yr.group(2) else None
        if low and 25_000 <= low <= 800_000:
            if high and high < low:
                high = None
            fmt, _ = format_salary_bounds(low, high, "year")
            return fmt, low, high, False

    return job.salary_text, None, None, None


def infer_yoe_info(title: str, description: str) -> tuple[str | None, int | None]:
    if _INTERN_TITLE_RE.search(title):
        return "Intern / 0 YOE", 0

    candidates: list[tuple[int, int | None]] = []
    for sent in _split_sentences(f"{title}\n{description}"):
        if _YOE_IGNORE_SENTENCE_RE.search(sent):
            continue
        sent_matches: list[tuple[int, int | None]] = []
        for pat in _YOE_PATTERNS:
            for m in pat.finditer(sent):
                low = int(m.group(1))
                high = int(m.group(2)) if (m.lastindex and m.lastindex >= 2 and m.group(2)) else None
                if low <= 15:
                    sent_matches.append((low, high))
        if sent_matches:
            if " or " in sent.lower():
                candidates.append(min(sent_matches, key=lambda pair: pair[0]))
            else:
                candidates.append(max(sent_matches, key=lambda pair: pair[0]))

    if candidates:
        strict_low, strict_high = max(candidates, key=lambda pair: pair[0])
        label = f"{strict_low}-{strict_high} YOE" if (strict_high and strict_high >= strict_low) else f"{strict_low}+ YOE"
        return label, strict_low

    if re.search(r"\b(?:entry[\s-]level|new grad|recent graduate|campus)\b", f"{title}\n{description}", re.IGNORECASE):
        return "0+ YOE", 0
    return None, None


def infer_education_summary(description: str, max_len: int = 185) -> str:
    if not description:
        return "Education requirements not listed"
    best_sent, best_hits = "", 0
    for sent in _split_sentences(description):
        hits = len(_EDU_RE.findall(sent))
        if hits > best_hits:
            best_hits, best_sent = hits, sent
    if not best_sent:
        return "Degree / education level not explicitly mentioned"
    return best_sent if len(best_sent) <= max_len else best_sent[: max_len - 3].rstrip() + "..."


def infer_key_descriptors(
    description: str,
    work_mode: str | None,
    commitment: str | None,
    max_len: int = 215,
) -> str:
    tags = [t for t in (work_mode, commitment) if t]
    prefix = f"[{' · '.join(tags)}] " if tags else ""

    best_sent, best_hits = "", 0
    for sent in _split_sentences(description):
        sl = sent.lower()
        if any(skip in sl for skip in ("equal opportunity", "401(k)", "dental", "bachelor", "master")):
            continue
        hits = len(_DESCRIPTOR_RE.findall(sent))
        if hits > best_hits:
            best_hits, best_sent = hits, sent

    sents = _split_sentences(description)
    body = best_sent or (sents[0] if sents else "No summary available.")
    combined = f"{prefix}{body}".strip()
    return combined if len(combined) <= max_len else combined[: max_len - 3].rstrip() + "..."


def extract_display_skills(full_text: str, user_skills: list[str], config: dict[str, Any]) -> list[str]:
    found: list[str] = []
    seen_lower: set[str] = set()

    for skill in user_skills:
        if _compile_skill_regex(skill).search(full_text) and skill.lower() not in seen_lower:
            found.append(skill)
            seen_lower.add(skill.lower())

    for item in config.get("display_skills", []):
        label = item["label"]
        if label.lower() in seen_lower:
            continue
        flags = 0 if label == "R" else re.IGNORECASE
        if re.search(item["pattern"], full_text, flags):
            found.append(label)
            seen_lower.add(label.lower())
    return found


# ---------------------------------------------------------------------------
# Tiered Scorers
# ---------------------------------------------------------------------------

def _score_skills(
    full_text: str,
    compiled_skills: list[tuple[str, re.Pattern[str]]],
    max_pts: int,
) -> tuple[int, list[str], str]:
    if not compiled_skills:
        base = int(round(max_pts * 0.5))
        return base, [], f"Skills ({base}/{max_pts}): no skills entered"

    matched_names: list[str] = []
    multi_hit = 0
    for name, pat in compiled_skills:
        hits = len(pat.findall(full_text))
        if hits > 0:
            matched_names.append(name)
            if hits >= 2:
                multi_hit += 1

    if not matched_names:
        return 0, [], f"Skills (0/{max_pts}): no requested skills matched"

    gate_floor = max_pts * 0.33
    coverage_share = (len(matched_names) / len(compiled_skills)) * (max_pts * 0.57)
    depth_share = min(max_pts * 0.10, (multi_hit / len(compiled_skills)) * (max_pts * 0.10))
    pts = min(max_pts, int(round(gate_floor + coverage_share + depth_share)))

    return (
        pts,
        matched_names,
        f"Skills ({pts}/{max_pts}): matched {', '.join(matched_names)} ({len(matched_names)}/{len(compiled_skills)})",
    )


def _score_internship_signal(title: str, description: str, commitment: str | None) -> tuple[int, str]:
    if _INTERN_TITLE_RE.search(title):
        return 25, "Internship Priority (25/25): 'intern' or 'co-op' is in the job title"
    if commitment and "intern" in commitment.lower():
        return 22, f"Internship Priority (22/25): job type listed as '{commitment}'"
    if _INTERN_DESC_RE.search(description):
        return 15, "Internship Priority (15/25): 'intern' or 'internship' mentioned in description"
    return 0, "Internship Priority (0/25): 'intern' not found in title or description"


def _score_pay(
    sal_text: str | None,
    sal_min: float | None,
    sal_max: float | None,
    is_hourly: bool | None,
    user_floor: float | None,
    user_floor_hourly: bool,
    max_pts: int,
) -> tuple[int, str]:
    if not sal_text and sal_min is None and sal_max is None:
        return 0, f"Pay (0/{max_pts}): pay not listed"

    disclosed_bonus = round(max_pts * 0.28)
    level_budget = max_pts - disclosed_bonus

    if sal_min is None and sal_max is None:
        pts = disclosed_bonus + 1
        return pts, f"Pay ({pts}/{max_pts}): listed as {sal_text}"

    mid = ((sal_min + sal_max) / 2.0) if (sal_min and sal_max) else (sal_max or sal_min or 0.0)
    if is_hourly:
        low_ref = user_floor if (user_floor and user_floor_hourly) else 18.0
        high_ref = max(low_ref * 1.8, 55.0)
    else:
        low_ref = user_floor if (user_floor and not user_floor_hourly) else 55_000.0
        high_ref = max(low_ref * 1.6, 140_000.0)

    if mid <= low_ref:
        level_pts = level_budget * 0.15
    elif mid >= high_ref:
        level_pts = float(level_budget)
    else:
        ratio = (mid - low_ref) / max(1.0, high_ref - low_ref)
        level_pts = level_budget * (0.15 + 0.85 * ratio)

    pts = min(max_pts, int(round(disclosed_bonus + level_pts)))
    return pts, f"Pay ({pts}/{max_pts}): {sal_text}"


def _score_timeframe(full_text: str, target_year: str, max_pts: int) -> tuple[int, str]:
    years_found = sorted({int(y) for y in _COHORT_YEAR_RE.findall(full_text)})

    if target_year == "any":
        pts = round(max_pts * 0.6)
        return pts, f"Start Timing ({pts}/{max_pts}): any start date selected"

    if target_year == "immediate":
        if not years_found:
            return max_pts, f"Start Timing ({max_pts}/{max_pts}): current / rolling opening"
        if 2026 in years_found or 2027 in years_found:
            pts = round(max_pts * 0.7)
            return pts, f"Start Timing ({pts}/{max_pts}): near-term ({', '.join(map(str, years_found))})"
        pts = round(max_pts * 0.2)
        return pts, f"Start Timing ({pts}/{max_pts}): future year ({', '.join(map(str, years_found))})"

    target_int = int(target_year)
    if target_int in years_found:
        return max_pts, f"Start Timing ({max_pts}/{max_pts}): mentions {target_year}"
    if not years_found:
        pts = round(max_pts * 0.38)
        return pts, f"Start Timing ({pts}/{max_pts}): rolling opening (no year specified)"

    future_diffs = [y - target_int for y in years_found if y > target_int]
    if future_diffs and min(future_diffs) == 1:
        pts = round(max_pts * 0.22)
        return pts, f"Start Timing ({pts}/{max_pts}): {target_int + 1} listing (ranked below {target_year})"
    return 0, f"Start Timing (0/{max_pts}): mentions {', '.join(map(str, years_found))}"


def _score_experience_standard(yoe_label: str | None, min_yoe: int | None, max_yoe_filter: int | None) -> tuple[int, str]:
    if max_yoe_filter is None:
        return 6, f"Experience (6/8): any experience level selected ({yoe_label or 'not listed'})"
    if min_yoe is not None:
        return 8, f"Experience (8/8): {yoe_label} fits your {max_yoe_filter}-year limit"
    return 3, "Experience (3/8): years of experience not explicitly listed"


def _score_role_archetype(
    title: str,
    description: str,
    selected_archetypes: list[str],
    config: dict[str, Any],
    max_pts: int = 6,
) -> tuple[int, str]:
    archetypes_cfg = config.get("role_archetypes", {})
    active_keys = [k for k in selected_archetypes if k in archetypes_cfg] or list(archetypes_cfg.keys())

    title_l, desc_l = title.lower(), description.lower()
    best_score = 0.0
    matched_labels: list[str] = []

    for key in active_keys:
        cfg = archetypes_cfg[key]
        desc_hits = sum(1 for term in cfg.get("responsibility_terms", []) if term in desc_l)
        title_hit = any(term in title_l for term in cfg.get("title_terms", []))

        desc_component = min(1.0, desc_hits / 5.0) * (max_pts * 0.80)
        title_component = (max_pts * 0.20) if title_hit else 0.0
        total = desc_component + title_component

        if total >= 1.8:
            matched_labels.append(cfg["label"])
        if total > best_score:
            best_score = total

    pts = min(max_pts, int(round(best_score)))
    if matched_labels:
        return pts, f"Work Style ({pts}/{max_pts}): description fits {', '.join(matched_labels[:3])}"
    return pts, f"Work Style ({pts}/{max_pts}): limited overlap with selected work styles"


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------

def filter_and_score_jobs(
    jobs: list[RawJob],
    criteria: SearchCriteria,
    config: dict[str, Any],
    states: dict[str, JobStateRecord],
) -> tuple[list[MatchedJob], FilterStats]:
    now = time.time()
    max_age_sec = min(max(1, criteria.max_age_days), 365) * 86400
    parsed_loc = criteria.parsed_location

    compiled_skills = [(s, _compile_skill_regex(s)) for s in criteria.skills if s.strip()]
    compiled_excludes = [_compile_skill_regex(t) for t in criteria.exclude_terms if t.strip()]
    user_floor, user_floor_hourly = parse_user_pay_floor(criteria.pay_floor_raw)

    is_intern_mode = criteria.is_internship_search
    max_yoe_cap = criteria.max_yoe

    stats = FilterStats(considered=len(jobs))
    ranked: list[MatchedJob] = []

    for job in jobs:
        state = states.get(job.job_id) or JobStateRecord(job_id=job.job_id)

        # Gate 1: User status & expiration toggles
        if criteria.hide_expired and state.is_expired:
            stats.dropped_status_or_expired += 1
            continue
        if criteria.status_filter == "saved" and state.status != "saved":
            stats.dropped_status_or_expired += 1
            continue
        if criteria.status_filter == "applied" and state.status != "applied":
            stats.dropped_status_or_expired += 1
            continue
        if criteria.status_filter == "new" and state.status != "none":
            stats.dropped_status_or_expired += 1
            continue

        viewing_saved_history = criteria.status_filter in {"saved", "applied"}

        # Gate 2: Listing Age (undated jobs pass and show as `Date N/A`)
        if not viewing_saved_history and job.posted_at is not None:
            if (now - job.posted_at) > max_age_sec:
                stats.dropped_age += 1
                continue

        # Gate 3: City or Entire-State Location Gate
        if not viewing_saved_history and not _passes_location_gate(job.location, parsed_loc, criteria.include_remote):
            stats.dropped_location += 1
            continue

        # Gate 4: Excluded Title Words
        if not viewing_saved_history and any(pat.search(job.title) for pat in compiled_excludes):
            stats.dropped_excluded_title += 1
            continue

        full_text = f"{job.title}\n{job.description}"

        # Gate 5: Strict Skills Gate (at least 1 requested skill required)
        skill_budget = 45 if is_intern_mode else 55
        s_pts, matched_skills, s_reason = _score_skills(full_text, compiled_skills, skill_budget)
        if not viewing_saved_history and compiled_skills and not matched_skills:
            stats.dropped_no_skills += 1
            continue

        # Gate 6: Strict Experience / YOE Gate
        yoe_label, min_yoe = infer_yoe_info(job.title, job.description)
        if not viewing_saved_history and max_yoe_cap is not None:
            if min_yoe is not None and min_yoe > max_yoe_cap:
                stats.dropped_yoe += 1
                continue
            if max_yoe_cap == 0 and _SENIOR_LEVEL_TITLE_RE.search(job.title) and not _INTERN_TITLE_RE.search(job.title):
                stats.dropped_yoe += 1
                continue

        sal_text, sal_min, sal_max, sal_is_hourly = infer_salary_info(job, full_text)

        if is_intern_mode:
            i_pts, i_reason = _score_internship_signal(job.title, job.description, job.commitment)
            p_pts, p_reason = _score_pay(sal_text, sal_min, sal_max, sal_is_hourly, user_floor, user_floor_hourly, 14)
            t_pts, t_reason = _score_timeframe(full_text, criteria.target_year, 10)
            r_pts, r_reason = _score_role_archetype(job.title, job.description, criteria.archetypes, config, 6)
            total_score = min(100, s_pts + i_pts + p_pts + t_pts + r_pts)
            reasons = [s_reason, i_reason, p_reason, t_reason, r_reason]
        else:
            p_pts, p_reason = _score_pay(sal_text, sal_min, sal_max, sal_is_hourly, user_floor, user_floor_hourly, 18)
            t_pts, t_reason = _score_timeframe(full_text, criteria.target_year, 13)
            e_pts, e_reason = _score_experience_standard(yoe_label, min_yoe, max_yoe_cap)
            r_pts, r_reason = _score_role_archetype(job.title, job.description, criteria.archetypes, config, 6)
            total_score = min(100, s_pts + p_pts + t_pts + e_pts + r_pts)
            reasons = [s_reason, p_reason, t_reason, e_reason, r_reason]

        if not viewing_saved_history and total_score < criteria.min_score:
            stats.dropped_min_score += 1
            continue

        posted_rel = format_relative_age(job.posted_at, with_ago=True)
        posted_age_text = f"Posted {posted_rel}" if posted_rel else "Date N/A"
        if job.posted_at is None:
            reasons.append("Posted Date: Date N/A (included because undated listings are allowed)")

        status_age_text = None
        if state.status in {"saved", "applied"} and state.status_updated_at:
            dur = format_relative_age(state.status_updated_at, with_ago=False)
            status_age_text = f"In {state.status.title()} {dur}"

        ranked.append(
            MatchedJob(
                job_id=job.job_id,
                url=job.url,
                apply_url=job.apply_url or job.url,
                title=job.title,
                company=job.company,
                location=job.location or "Location not listed",
                source=job.source,
                score=total_score,
                reasons=reasons,
                description=job.description or "No full description returned by feed.",
                posted_age_text=posted_age_text,
                salary_text=sal_text,
                yoe_label=yoe_label,
                education_summary=infer_education_summary(job.description),
                key_descriptors=infer_key_descriptors(job.description, job.work_mode, job.commitment),
                skills=extract_display_skills(full_text, criteria.skills, config),
                is_expired=state.is_expired,
                status=state.status,
                status_age_text=status_age_text,
                journal_note=state.journal_note,
            )
        )

    ranked.sort(key=lambda j: (j.is_expired, -j.score))
    stats.shown = len(ranked)
    return ranked, stats