"""
sources.py - Broad, company-agnostic keyless job fetchers (Indeed, Glassdoor,
ZipRecruiter via python-jobspy + Remotive & Himalayas remote JSON APIs),
city/state location parser, and dual Google X-Ray link builders.

Zero company-specific Greenhouse/Lever lists and zero API keys required.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
import hashlib
import html
import math
import re
from typing import Any
from urllib.parse import quote_plus

from bs4 import BeautifulSoup
import httpx


# ---------------------------------------------------------------------------
# US State Lookup Table (Supports city + entire-state location inputs)
# ---------------------------------------------------------------------------

US_STATE_NAME_TO_ABBR: dict[str, str] = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME",
    "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE",
    "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH",
    "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX",
    "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}
US_STATE_ABBR_TO_NAME: dict[str, str] = {abbr: name.title() for name, abbr in US_STATE_NAME_TO_ABBR.items()}


@dataclass(slots=True)
class ParsedLocation:
    """Normalized representation of a user's City, State, or Nationwide input."""
    raw: str
    mode: str                     # 'any' | 'remote_only' | 'state' | 'city'
    city: str | None = None
    state_name: str | None = None
    state_abbr: str | None = None
    board_query: str = "United States"


def parse_location_input(raw: str) -> ParsedLocation:
    """
    Interpret user location text:
    - '' / 'USA' / 'United States' -> nationwide search
    - 'Remote'                     -> remote-only search
    - 'Illinois' or 'IL'           -> entire-state search (matches any city in IL)
    - 'Chicago, IL' or 'Chicago'   -> city-specific search
    """
    cleaned = " ".join(raw.strip().split())
    if not cleaned:
        return ParsedLocation(raw="", mode="any", board_query="United States")

    low = cleaned.lower()
    if low in {"us", "usa", "united states", "nationwide", "anywhere"}:
        return ParsedLocation(raw=cleaned, mode="any", board_query="United States")
    if low == "remote":
        return ParsedLocation(raw=cleaned, mode="remote_only", board_query="United States")

    # Strip trailing ", USA" or ", US"
    trimmed = re.sub(r",?\s*(?:usa|united states|us)$", "", cleaned, flags=re.IGNORECASE).strip(" ,")
    t_low = trimmed.lower()
    t_up = trimmed.upper()

    # Exact whole-state match by full name ("Illinois") or 2-letter code ("IL")
    if t_low in US_STATE_NAME_TO_ABBR:
        abbr = US_STATE_NAME_TO_ABBR[t_low]
        name = US_STATE_ABBR_TO_NAME[abbr]
        return ParsedLocation(raw=cleaned, mode="state", state_name=name, state_abbr=abbr, board_query=name)

    if t_up in US_STATE_ABBR_TO_NAME:
        name = US_STATE_ABBR_TO_NAME[t_up]
        return ParsedLocation(raw=cleaned, mode="state", state_name=name, state_abbr=t_up, board_query=name)

    # City + State (e.g. "Chicago, IL" or "Chicago, Illinois")
    if "," in trimmed:
        parts = [p.strip() for p in trimmed.split(",") if p.strip()]
        city = parts[0]
        state_part = parts[1] if len(parts) > 1 else ""
        s_abbr = None
        s_name = None
        if state_part.upper() in US_STATE_ABBR_TO_NAME:
            s_abbr = state_part.upper()
            s_name = US_STATE_ABBR_TO_NAME[s_abbr]
        elif state_part.lower() in US_STATE_NAME_TO_ABBR:
            s_abbr = US_STATE_NAME_TO_ABBR[state_part.lower()]
            s_name = US_STATE_ABBR_TO_NAME[s_abbr]
        query = f"{city}, {s_abbr}" if s_abbr else trimmed
        return ParsedLocation(
            raw=cleaned, mode="city", city=city, state_name=s_name, state_abbr=s_abbr, board_query=query
        )

    # City + trailing 2-letter state without comma (e.g. "Chicago IL")
    m_nocomma = re.match(r"^(.+?)\s+([A-Za-z]{2})$", trimmed)
    if m_nocomma and m_nocomma.group(2).upper() in US_STATE_ABBR_TO_NAME:
        city = m_nocomma.group(1).strip()
        s_abbr = m_nocomma.group(2).upper()
        s_name = US_STATE_ABBR_TO_NAME[s_abbr]
        return ParsedLocation(
            raw=cleaned, mode="city", city=city, state_name=s_name, state_abbr=s_abbr, board_query=f"{city}, {s_abbr}"
        )

    # Plain city name (e.g. "Chicago")
    return ParsedLocation(raw=cleaned, mode="city", city=trimmed, board_query=trimmed)


@dataclass(slots=True)
class SearchCriteria:
    """Dynamic filter criteria constructed from the UI form on every search."""
    skills: list[str] = field(default_factory=list)
    archetypes: list[str] = field(default_factory=list)
    target_year: str = "2027"
    experience_level: str = "2"        # 'intern' | '0' | '2' | '4' | 'any'
    search_seed: str = ""
    pay_floor_raw: str = ""
    max_age_days: int = 30
    location: str = "Chicago, IL"
    include_remote: bool = True
    exclude_terms: list[str] = field(default_factory=list)
    min_score: int = 30
    status_filter: str = "all"
    hide_expired: bool = False

    @property
    def parsed_location(self) -> ParsedLocation:
        return parse_location_input(self.location)

    @property
    def is_internship_search(self) -> bool:
        return self.experience_level == "intern"

    @property
    def max_yoe(self) -> int | None:
        if self.experience_level in {"intern", "0"}:
            return 0
        if self.experience_level in {"2", "4"}:
            return int(self.experience_level)
        return None

    def fetch_cache_key(self) -> tuple[str, int, str, str, bool, bool]:
        """Cache key covering inputs that alter external job board queries."""
        first_skill = self.skills[0].lower() if self.skills else ""
        second_skill = self.skills[1].lower() if len(self.skills) >= 2 else ""
        seed = self.search_seed.strip().lower() or first_skill or "python"
        return (
            self.parsed_location.board_query.lower(),
            min(max(1, self.max_age_days), 365),
            seed,
            second_skill,
            self.is_internship_search,
            self.include_remote or (self.parsed_location.mode == "remote_only"),
        )


@dataclass(slots=True)
class RawJob:
    """Canonical job object returned by every broad keyless source."""
    job_id: str
    source_key: str
    source: str
    company: str
    title: str
    location: str
    url: str
    apply_url: str
    description: str
    posted_at: float | None = None
    salary_text: str | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    salary_is_hourly: bool | None = None
    work_mode: str | None = None
    commitment: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RawJob:
        valid = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in data.items() if k in valid})


# ---------------------------------------------------------------------------
# Normalization Helpers
# ---------------------------------------------------------------------------

def make_job_id(url: str, company: str, title: str, location: str) -> str:
    seed = url.strip().lower() if url.strip() else f"{company}|{title}|{location}".lower()
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def clean_html(raw_text: str) -> str:
    if not raw_text:
        return ""
    unescaped = html.unescape(raw_text)
    soup = BeautifulSoup(unescaped, "html.parser")
    text = soup.get_text("\n", strip=True)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def parse_any_timestamp(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if math.isnan(float(value)) or value <= 0:
            return None
        # Distinguish millisecond timestamps from second timestamps
        return float(value) / 1000.0 if value > 1e12 else float(value)
    if hasattr(value, "to_pydatetime"):
        try:
            value = value.to_pydatetime()
        except Exception:
            return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc).timestamp()
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or cleaned.lower() in {"nan", "nat", "none"}:
            return None
        try:
            dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _safe_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and math.isnan(val):
        return ""
    text = str(val).strip()
    return "" if text.lower() in {"nan", "none", "nat"} else text


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        num = float(val)
        return None if math.isnan(num) or num <= 0 else num
    except (TypeError, ValueError):
        return None


def format_salary_bounds(
    low: float | None,
    high: float | None,
    interval: str | None = None,
) -> tuple[str | None, bool | None]:
    if low is None and high is None:
        return None, None
    sample = high if high is not None else low
    if sample is None or sample <= 0:
        return None, None

    norm = (interval or "").lower()
    is_hourly = "hour" in norm or norm == "hr" or sample < 250

    def _fmt(v: float) -> str:
        if is_hourly:
            return f"${int(round(v))}" if abs(v - round(v)) < 0.05 else f"${v:.2f}"
        if v >= 1000:
            k = v / 1000.0
            return f"${int(round(k))}k" if abs(k - round(k)) < 0.05 else f"${k:.1f}k"
        return f"${int(round(v))}"

    suffix = "/hr" if is_hourly else "/yr"
    if low and high and abs(low - high) > 0.01:
        return f"{_fmt(low)}-{_fmt(high)}{suffix}", is_hourly
    return f"{_fmt(sample)}{suffix}", is_hourly


# ---------------------------------------------------------------------------
# Keyless Broad Fetchers: Indeed, Glassdoor, ZipRecruiter (python-jobspy)
# ---------------------------------------------------------------------------

def _build_jobspy_query(criteria: SearchCriteria, config: dict[str, Any]) -> str:
    primary_skill = criteria.skills[0] if criteria.skills else ""

    if criteria.search_seed.strip():
        base = criteria.search_seed.strip()
    elif primary_skill:
        arch_map = config.get("role_archetypes", {})
        role_hint = ""
        if criteria.archetypes and criteria.archetypes[0] in arch_map:
            role_hint = arch_map[criteria.archetypes[0]]["title_terms"][0]
        base = f"{primary_skill} {role_hint}".strip()
    else:
        base = "Python Analyst"

    if criteria.is_internship_search and "intern" not in base.lower():
        base = f"{base} intern"
    return base


def _run_jobspy_site_sync(
    site: str,
    search_term: str,
    parsed_loc: ParsedLocation,
    hours_old: int,
    job_type: str | None = None,
    results_wanted: int = 40,
) -> list[RawJob]:
    """Run one JobSpy site scrape in a worker thread with city or state-wide radius."""
    from jobspy import scrape_jobs

    kwargs: dict[str, Any] = {
        "site_name": [site],
        "search_term": search_term,
        "location": parsed_loc.board_query,
        "results_wanted": results_wanted,
        "hours_old": hours_old,
        "country_indeed": "USA",
        "description_format": "markdown",
        "verbose": 0,
    }
    if parsed_loc.mode == "remote_only":
        kwargs["is_remote"] = True
    elif parsed_loc.mode == "state":
        # Wider radius helps cover cities across an entire state
        kwargs["distance"] = 100
    elif parsed_loc.mode == "city":
        kwargs["distance"] = 50

    if job_type:
        kwargs["job_type"] = job_type

    df = scrape_jobs(**kwargs)
    if df is None or df.empty:
        return []

    source_key = f"jobspy:{site}:{parsed_loc.board_query.lower()}:{search_term.lower()}:{job_type or 'any'}"
    site_label = "ZipRecruiter" if site == "zip_recruiter" else site.title()
    jobs: list[RawJob] = []

    for row in df.to_dict(orient="records"):
        url = _safe_str(row.get("job_url"))
        apply_url = _safe_str(row.get("job_url_direct")) or url
        title = _safe_str(row.get("title"))
        company = _safe_str(row.get("company")) or "Unknown Company"
        loc = _safe_str(row.get("location")) or parsed_loc.board_query
        if not title or not url:
            continue

        min_amt = _safe_float(row.get("min_amount"))
        max_amt = _safe_float(row.get("max_amount"))
        interval = _safe_str(row.get("interval"))
        sal_text, is_hourly = format_salary_bounds(min_amt, max_amt, interval)

        is_remote = row.get("is_remote")
        work_mode = "Remote" if is_remote is True else None
        commitment = _safe_str(row.get("job_type")).replace("_", " ").title() or None

        jobs.append(
            RawJob(
                job_id=make_job_id(url, company, title, loc),
                source_key=source_key,
                source=site_label,
                company=company,
                title=title,
                location=loc,
                url=url,
                apply_url=apply_url,
                description=_safe_str(row.get("description")),
                posted_at=parse_any_timestamp(row.get("date_posted")),
                salary_text=sal_text,
                salary_min=min_amt,
                salary_max=max_amt,
                salary_is_hourly=is_hourly,
                work_mode=work_mode,
                commitment=commitment,
            )
        )
    return jobs


# ---------------------------------------------------------------------------
# Keyless Broad Remote JSON APIs: Remotive & Himalayas
# ---------------------------------------------------------------------------

async def fetch_remotive(client: httpx.AsyncClient, criteria: SearchCriteria) -> list[RawJob]:
    search_seed = "intern" if criteria.is_internship_search else (criteria.skills[0] if criteria.skills else "python")
    source_key = f"remotive:{search_seed.lower()}"
    resp = await client.get(
        "https://remotive.com/api/remote-jobs",
        params={"search": search_seed, "limit": 40},
    )
    resp.raise_for_status()

    jobs: list[RawJob] = []
    for item in resp.json().get("jobs", []):
        url = _safe_str(item.get("url"))
        title = _safe_str(item.get("title"))
        company = _safe_str(item.get("company_name")) or "Unknown"
        loc = _safe_str(item.get("candidate_required_location")) or "Remote"
        if "remote" not in loc.lower():
            loc = f"Remote ({loc})"
        if not title or not url:
            continue

        jobs.append(
            RawJob(
                job_id=make_job_id(url, company, title, loc),
                source_key=source_key,
                source="Remotive",
                company=company,
                title=title,
                location=loc,
                url=url,
                apply_url=url,
                description=clean_html(_safe_str(item.get("description"))),
                posted_at=parse_any_timestamp(item.get("publication_date")),
                salary_text=_safe_str(item.get("salary")) or None,
                work_mode="Remote",
                commitment=_safe_str(item.get("job_type")).replace("_", " ").title() or None,
            )
        )
    return jobs


async def fetch_himalayas(client: httpx.AsyncClient, criteria: SearchCriteria) -> list[RawJob]:
    """Fetch remote US-eligible roles from Himalayas' free keyless search endpoint."""
    seed = "intern" if criteria.is_internship_search else (criteria.skills[0] if criteria.skills else "python")
    source_key = f"himalayas:{seed.lower()}"
    resp = await client.get(
        "https://himalayas.app/jobs/api/search",
        params={"q": seed, "country": "US", "sort": "recent"},
    )
    resp.raise_for_status()

    jobs: list[RawJob] = []
    for item in resp.json().get("jobs", []):
        guid_url = _safe_str(item.get("guid"))
        apply_url = _safe_str(item.get("applicationLink")) or guid_url
        url = guid_url or apply_url
        title = _safe_str(item.get("title"))
        company = _safe_str(item.get("companyName")) or "Unknown"
        if not title or not url:
            continue

        restrictions = item.get("locationRestrictions") or []
        loc = f"Remote ({', '.join(restrictions[:3])})" if restrictions else "Remote (Worldwide)"

        low = _safe_float(item.get("minSalary"))
        high = _safe_float(item.get("maxSalary"))
        sal_text, is_hourly = format_salary_bounds(low, high)

        jobs.append(
            RawJob(
                job_id=make_job_id(url, company, title, loc),
                source_key=source_key,
                source="Himalayas",
                company=company,
                title=title,
                location=loc,
                url=url,
                apply_url=apply_url,
                description=clean_html(_safe_str(item.get("description"))),
                posted_at=parse_any_timestamp(item.get("pubDate")),
                salary_text=sal_text,
                salary_min=low,
                salary_max=high,
                salary_is_hourly=is_hourly,
                work_mode="Remote",
                commitment=_safe_str(item.get("employmentType")) or None,
            )
        )
    return jobs


# ---------------------------------------------------------------------------
# Master Concurrent Orchestrator (100% Broad, Company-Agnostic Sources)
# ---------------------------------------------------------------------------

async def fetch_all_sources(
    config: dict[str, Any],
    criteria: SearchCriteria,
) -> tuple[list[RawJob], list[str], set[str]]:
    """
    Query all broad keyless job boards concurrently.
    Returns `(deduplicated_jobs, per_feed_console_lines, succeeded_source_keys)`.
    """
    age_days = min(max(1, criteria.max_age_days), 365)
    hours_old = age_days * 24
    parsed_loc = criteria.parsed_location
    broad_query = _build_jobspy_query(criteria, config)
    native_job_type = "internship" if criteria.is_internship_search else None

    tasks: list[tuple[str, str, Any]] = [
        (
            f"Indeed — \"{broad_query}\" in {parsed_loc.board_query}",
            f"jobspy:indeed:{parsed_loc.board_query.lower()}:{broad_query.lower()}:{native_job_type or 'any'}",
            asyncio.to_thread(_run_jobspy_site_sync, "indeed", broad_query, parsed_loc, hours_old, native_job_type, 45),
        ),
        (
            f"Glassdoor — \"{broad_query}\" in {parsed_loc.board_query}",
            f"jobspy:glassdoor:{parsed_loc.board_query.lower()}:{broad_query.lower()}:{native_job_type or 'any'}",
            asyncio.to_thread(_run_jobspy_site_sync, "glassdoor", broad_query, parsed_loc, hours_old, native_job_type, 25),
        ),
    ]

    # Add a second focused Indeed pass for a distinct 2nd skill (e.g. C# alongside Python)
    if len(criteria.skills) >= 2 and criteria.skills[1].lower() not in broad_query.lower():
        second_query = f"{criteria.skills[1]} intern" if criteria.is_internship_search else criteria.skills[1]
        tasks.append(
            (
                f"Indeed — \"{second_query}\" in {parsed_loc.board_query}",
                f"jobspy:indeed:{parsed_loc.board_query.lower()}:{second_query.lower()}:{native_job_type or 'any'}",
                asyncio.to_thread(_run_jobspy_site_sync, "indeed", second_query, parsed_loc, hours_old, native_job_type, 30),
            )
        )

    want_remote = criteria.include_remote or (parsed_loc.mode == "remote_only")
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        if want_remote:
            seed = "intern" if criteria.is_internship_search else (criteria.skills[0] if criteria.skills else "python")
            tasks.append(("Remotive (Remote)", f"remotive:{seed.lower()}", fetch_remotive(client, criteria)))
            tasks.append(("Himalayas (Remote US)", f"himalayas:{seed.lower()}", fetch_himalayas(client, criteria)))

        results = await asyncio.gather(*(coro for _, _, coro in tasks), return_exceptions=True)

    seen_ids: set[str] = set()
    all_jobs: list[RawJob] = []
    succeeded_keys: set[str] = set()
    feed_lines: list[str] = []

    for (label, source_key, _), res in zip(tasks, results):
        if isinstance(res, Exception):
            feed_lines.append(f"{label}: failed ({type(res).__name__})")
            continue
        succeeded_keys.add(source_key)
        unique_added = 0
        for job in res:
            if job.job_id not in seen_ids:
                seen_ids.add(job.job_id)
                all_jobs.append(job)
                unique_added += 1
        feed_lines.append(f"{label}: {unique_added} unique postings")

    return all_jobs, feed_lines, succeeded_keys


# ---------------------------------------------------------------------------
# Dual Google X-Ray Link Builders (City & Entire-State Aware)
# ---------------------------------------------------------------------------

def _google_tbs_for_days(max_age_days: int) -> str:
    if max_age_days <= 1:
        return "qdr:d"
    if max_age_days <= 7:
        return "qdr:w"
    if max_age_days <= 31:
        return "qdr:m"
    return "qdr:y"


def build_google_xray_links(criteria: SearchCriteria, config: dict[str, Any]) -> dict[str, str]:
    top_skills = criteria.skills[:4] or ["Python", "C#"]
    skill_clause = "(" + " OR ".join(f'"{s}"' if " " in s or "#" in s else s for s in top_skills) + ")"

    archetypes_cfg = config.get("role_archetypes", {})
    role_words = [
        archetypes_cfg[a]["title_terms"][0]
        for a in criteria.archetypes[:3]
        if a in archetypes_cfg and archetypes_cfg[a].get("title_terms")
    ]
    role_clause = "(" + " OR ".join(f'"{w}"' for w in role_words) + ")" if role_words else ""

    if criteria.is_internship_search:
        year_part = f' "{criteria.target_year}"' if criteria.target_year in {"2027", "2028"} else ""
        time_clause = f'(Intern OR Internship OR "Co-op"){year_part}'
    elif criteria.target_year in {"2027", "2028"}:
        time_clause = f'("{criteria.target_year}" OR "Entry Level" OR "New Grad")'
    elif criteria.max_yoe == 0:
        time_clause = '("Entry Level" OR "New Grad" OR Junior)'
    else:
        time_clause = ""

    # Build city, entire-state, or remote location clause for Google
    loc = criteria.parsed_location
    loc_parts: list[str] = []
    if loc.mode == "state" and loc.state_name and loc.state_abbr:
        loc_parts.extend([f'"{loc.state_name}"', f'", {loc.state_abbr}"'])
    elif loc.mode == "city" and loc.city:
        loc_parts.append(f'"{loc.city}"')
    if criteria.include_remote or loc.mode == "remote_only":
        loc_parts.append("Remote")
    loc_clause = "(" + " OR ".join(loc_parts) + ")" if len(loc_parts) > 1 else (loc_parts[0] if loc_parts else "")

    neg_terms = [t.strip().replace(".", "") for t in criteria.exclude_terms[:5] if t.strip()]
    neg_clause = " ".join(f'-"{t}"' if " " in t else f"-{t}" for t in neg_terms)

    base_query = " ".join(p for p in (skill_clause, role_clause, time_clause, loc_clause, neg_clause) if p)

    ats_sites = (
        "(site:myworkdayjobs.com OR site:icims.com OR site:boards.greenhouse.io OR "
        "site:jobs.lever.co OR site:jobs.ashbyhq.com OR site:jobs.smartrecruiters.com OR site:taleo.net)"
    )
    ats_query = f"{ats_sites} {base_query}".strip()
    open_query = f'("careers" OR "apply" OR "job") {base_query}'.strip()

    tbs = _google_tbs_for_days(min(max(1, criteria.max_age_days), 365))
    return {
        "ats_query": ats_query,
        "ats_url": f"https://www.google.com/search?q={quote_plus(ats_query)}&tbs={tbs}",
        "open_query": open_query,
        "open_url": f"https://www.google.com/search?q={quote_plus(open_query)}&tbs={tbs}",
        "age_window_label": f"past {min(max(1, criteria.max_age_days), 365)} days",
    }