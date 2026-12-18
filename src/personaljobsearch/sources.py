"""
sources.py - Async job fetchers for keyless ATS boards and optional user-keyed APIs.

Each provider returns normalized `RawJob` records with:
- Deterministic `job_id` for SQLite state persistence
- `source_key` scoped to the exact feed (used for safe expiration checks)
- Both `url` (posting page) and `apply_url` (direct application link)
- Structured metadata (posted_at, salary_text, work_mode, commitment) when exposed
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import html
import os
from typing import Any

from bs4 import BeautifulSoup
import httpx


@dataclass(slots=True)
class RawJob:
    """Canonical job object returned by every source before heuristic enrichment & scoring."""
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
    work_mode: str | None = None
    commitment: str | None = None
    company_description: str | None = None
    logo_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RawJob:
        return cls(**data)


def make_job_id(url: str, company: str, title: str, location: str) -> str:
    """
    Create a short, deterministic, URL-safe ID for a job listing.
    Uses canonical URL when available so duplicate URLs share state; falls back to
    company|title|location if a feed omits URLs.
    """
    seed = url.strip().lower() if url.strip() else f"{company}|{title}|{location}".lower()
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def clean_html(raw_text: str) -> str:
    """Unescape HTML entities (needed for Greenhouse) and normalize to clean readable paragraphs."""
    if not raw_text:
        return ""
    unescaped = html.unescape(raw_text)
    soup = BeautifulSoup(unescaped, "html.parser")
    text = soup.get_text("\n", strip=True)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


def parse_iso_timestamp(value: str | None) -> float | None:
    """Parse an ISO-8601 date string into a UTC Unix timestamp."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def format_salary_bounds(
    low: float | int | None,
    high: float | int | None,
    interval: str | None = None,
) -> str | None:
    """Format numeric pay bounds cleanly as `$63k-$88k/yr` or `$21-$25/hr`."""
    if low is None and high is None:
        return None

    low_f = float(low) if low is not None else None
    high_f = float(high) if high is not None else None
    sample = high_f if high_f is not None else low_f
    if sample is None or sample <= 0:
        return None

    norm_interval = (interval or "").lower()
    is_hourly = "hour" in norm_interval or norm_interval == "hr" or sample < 250

    def _fmt(val: float) -> str:
        if is_hourly:
            return f"${int(round(val))}" if abs(val - round(val)) < 0.05 else f"${val:.2f}"
        if val >= 1000:
            k = val / 1000.0
            return f"${int(round(k))}k" if abs(k - round(k)) < 0.05 else f"${k:.1f}k"
        return f"${int(round(val))}"

    suffix = "/hr" if is_hourly else "/yr"
    if low_f and high_f and abs(low_f - high_f) > 0.01:
        return f"{_fmt(low_f)}-{_fmt(high_f)}{suffix}"
    return f"{_fmt(sample)}{suffix}"


def _normalize_work_mode(raw: str | None) -> str | None:
    """Normalize ATS workplaceType values to Onsite / Hybrid / Remote."""
    if not raw:
        return None
    val = raw.strip().lower()
    if "remote" in val:
        return "Remote"
    if "hybrid" in val:
        return "Hybrid"
    if "on-site" in val or "onsite" in val or "office" in val:
        return "Onsite"
    return None


def _normalize_commitment(raw: str | None) -> str | None:
    """Normalize commitment strings like `full_time` or `Full-time`."""
    if not raw:
        return None
    val = raw.strip().lower()
    mapping = {
        "full_time": "Full Time",
        "full-time": "Full Time",
        "full time": "Full Time",
        "part_time": "Part Time",
        "part-time": "Part Time",
        "part time": "Part Time",
        "intern": "Internship",
        "internship": "Internship",
        "co-op": "Co-op",
        "contract": "Contract",
        "permanent": "Full Time",
    }
    return mapping.get(val, raw.strip().title())


async def fetch_greenhouse(
    client: httpx.AsyncClient,
    entry: dict[str, Any],
) -> list[RawJob]:
    """Fetch postings from a public Greenhouse board (no API key required)."""
    company = entry["name"]
    slug = entry["slug"]
    source_key = f"greenhouse:{slug}"
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
    resp = await client.get(url, params={"content": "true", "pay_transparency": "true"})
    resp.raise_for_status()

    jobs: list[RawJob] = []
    for item in resp.json().get("jobs", []):
        job_url = item.get("absolute_url", "").strip()
        # Greenhouse embeds the application form on the posting page under `#app`
        apply_url = f"{job_url}#app" if job_url and "#" not in job_url else job_url

        # Extract structured pay transparency if provided by the board
        salary_text = None
        pay_ranges = item.get("pay_input_ranges") or []
        if pay_ranges and isinstance(pay_ranges, list):
            first = pay_ranges[0]
            min_c = first.get("min_cents")
            max_c = first.get("max_cents")
            low = (min_c / 100.0) if isinstance(min_c, (int, float)) else None
            high = (max_c / 100.0) if isinstance(max_c, (int, float)) else None
            salary_text = format_salary_bounds(low, high)

        posted_at = parse_iso_timestamp(item.get("first_published") or item.get("updated_at"))
        title = item.get("title", "").strip()
        location = item.get("location", {}).get("name", "").strip()

        jobs.append(
            RawJob(
                job_id=make_job_id(job_url, company, title, location),
                source_key=source_key,
                source="Greenhouse",
                company=company,
                title=title,
                location=location,
                url=job_url,
                apply_url=apply_url,
                description=clean_html(item.get("content", "")),
                posted_at=posted_at,
                salary_text=salary_text,
                company_description=entry.get("description") or None,
                logo_url=entry.get("logo_url") or None,
            )
        )
    return jobs


async def fetch_lever(
    client: httpx.AsyncClient,
    entry: dict[str, Any],
) -> list[RawJob]:
    """Fetch postings from a public Lever board (no API key required)."""
    company = entry["name"]
    slug = entry["slug"]
    source_key = f"lever:{slug}"
    url = f"https://api.lever.co/v0/postings/{slug}"
    resp = await client.get(url, params={"mode": "json"})
    resp.raise_for_status()

    jobs: list[RawJob] = []
    for item in resp.json():
        parts = [item.get("descriptionPlain", ""), item.get("additionalPlain", "")]
        for section in item.get("lists", []):
            header = section.get("text", "").strip()
            body = clean_html(section.get("content", ""))
            if header:
                parts.append(header)
            if body:
                parts.append(body)

        job_url = item.get("hostedUrl", "").strip()
        # Lever exposes a dedicated direct application form URL
        apply_url = (item.get("applyUrl") or job_url).strip()

        created_ms = item.get("createdAt")
        posted_at = (created_ms / 1000.0) if isinstance(created_ms, (int, float)) else None

        categories = item.get("categories") or {}
        work_mode = _normalize_work_mode(item.get("workplaceType"))
        commitment = _normalize_commitment(categories.get("commitment"))

        salary_text = None
        sal = item.get("salaryRange")
        if isinstance(sal, dict):
            salary_text = format_salary_bounds(sal.get("min"), sal.get("max"), sal.get("interval"))

        title = item.get("text", "").strip()
        location = categories.get("location", "").strip()

        jobs.append(
            RawJob(
                job_id=make_job_id(job_url, company, title, location),
                source_key=source_key,
                source="Lever",
                company=company,
                title=title,
                location=location,
                url=job_url,
                apply_url=apply_url,
                description="\n".join(p.strip() for p in parts if p and p.strip()),
                posted_at=posted_at,
                salary_text=salary_text,
                work_mode=work_mode,
                commitment=commitment,
                company_description=entry.get("description") or None,
                logo_url=entry.get("logo_url") or None,
            )
        )
    return jobs


async def fetch_adzuna_query(
    client: httpx.AsyncClient,
    app_id: str,
    app_key: str,
    country: str,
    what: str,
    where: str,
    results_per_page: int = 20,
) -> list[RawJob]:
    """Fetch postings from Adzuna using the user's personal `.env` API keys."""
    source_key = f"adzuna:{where.strip().lower()}:{what.strip().lower()}"
    url = f"https://api.adzuna.com/v1/api/jobs/{country}/search/1"
    params = {
        "app_id": app_id,
        "app_key": app_key,
        "what": what,
        "where": where,
        "results_per_page": results_per_page,
        "content-type": "application/json",
    }
    resp = await client.get(url, params=params)
    resp.raise_for_status()

    jobs: list[RawJob] = []
    for item in resp.json().get("results", []):
        job_url = item.get("redirect_url", "").strip()
        company = item.get("company", {}).get("display_name", "Unknown").strip()
        title = item.get("title", "").strip()
        location = item.get("location", {}).get("display_name", "").strip()

        salary_text = format_salary_bounds(item.get("salary_min"), item.get("salary_max"))
        commitment = _normalize_commitment(item.get("contract_time") or item.get("contract_type"))

        jobs.append(
            RawJob(
                job_id=make_job_id(job_url, company, title, location),
                source_key=source_key,
                source="Adzuna",
                company=company,
                title=title,
                location=location,
                url=job_url,
                apply_url=job_url,
                description=clean_html(item.get("description", "")),
                posted_at=parse_iso_timestamp(item.get("created")),
                salary_text=salary_text,
                commitment=commitment,
            )
        )
    return jobs


async def fetch_all_sources(
    config: dict[str, Any],
    location_query: str,
) -> tuple[list[RawJob], list[str], set[str]]:
    """
    Run all configured ATS boards and enabled API sources concurrently.

    Returns:
        (deduplicated_jobs, status_messages, succeeded_source_keys)
    """
    tasks: list[tuple[str, str, Any]] = []  # (display_label, source_key, coroutine)
    status: list[str] = []

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        # 1. Keyless ATS boards from config.json
        for entry in config.get("ats_companies", []):
            provider = entry["provider"].lower()
            name = entry["name"]
            slug = entry["slug"]
            if provider == "greenhouse":
                tasks.append((f"Greenhouse:{name}", f"greenhouse:{slug}", fetch_greenhouse(client, entry)))
            elif provider == "lever":
                tasks.append((f"Lever:{name}", f"lever:{slug}", fetch_lever(client, entry)))

        # 2. Optional Adzuna API (runs only when the user puts their own keys in .env)
        adzuna_id = os.getenv("ADZUNA_APP_ID", "").strip()
        adzuna_key = os.getenv("ADZUNA_APP_KEY", "").strip()
        adzuna_country = os.getenv("ADZUNA_COUNTRY", "us").strip() or "us"

        if adzuna_id and adzuna_key:
            for query in config.get("adzuna_queries", []):
                s_key = f"adzuna:{location_query.strip().lower()}:{query.strip().lower()}"
                tasks.append(
                    (
                        f"Adzuna:{query}",
                        s_key,
                        fetch_adzuna_query(
                            client, adzuna_id, adzuna_key, adzuna_country, query, location_query
                        ),
                    )
                )
        else:
            status.append("Adzuna: skipped (add ADZUNA_APP_ID & ADZUNA_APP_KEY to .env to enable)")

        results = await asyncio.gather(*(coro for _, _, coro in tasks), return_exceptions=True)

    seen_ids: set[str] = set()
    all_jobs: list[RawJob] = []
    succeeded_keys: set[str] = set()

    for (label, source_key, _), res in zip(tasks, results):
        if isinstance(res, Exception):
            status.append(f"{label}: error ({type(res).__name__})")
            continue
        succeeded_keys.add(source_key)
        for job in res:
            if job.job_id not in seen_ids:
                seen_ids.add(job.job_id)
                all_jobs.append(job)

    status.insert(
        0,
        f"Fetched {len(all_jobs)} unique postings across {len(succeeded_keys)}/{len(tasks)} active feeds",
    )
    return all_jobs, status, succeeded_keys