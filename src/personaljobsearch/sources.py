"""
sources.py - Async job fetchers for keyless ATS boards and optional user-keyed APIs.

To add a new job API later:
1. Add its env var name to `.env.example`.
2. Write an async `fetch_<provider>(client, ...)` function returning `list[RawJob]`.
3. Register it inside `fetch_all_sources()`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import html
import os
from typing import Any

from bs4 import BeautifulSoup
import httpx


@dataclass(slots=True)
class RawJob:
    """Canonical job object returned by every source before scoring."""
    source: str
    company: str
    title: str
    location: str
    url: str
    description: str


def clean_html(raw_text: str) -> str:
    """Unescape HTML entities (required for Greenhouse) and strip tags to plain text."""
    if not raw_text:
        return ""
    unescaped = html.unescape(raw_text)
    return BeautifulSoup(unescaped, "html.parser").get_text(" ", strip=True)


async def fetch_greenhouse(
    client: httpx.AsyncClient,
    company: str,
    slug: str,
) -> list[RawJob]:
    """Fetch full job postings from a public Greenhouse board (no API key required)."""
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
    resp = await client.get(url, params={"content": "true"})
    resp.raise_for_status()

    jobs: list[RawJob] = []
    for item in resp.json().get("jobs", []):
        jobs.append(
            RawJob(
                source="Greenhouse",
                company=company,
                title=item.get("title", "").strip(),
                location=item.get("location", {}).get("name", "").strip(),
                url=item.get("absolute_url", "").strip(),
                description=clean_html(item.get("content", "")),
            )
        )
    return jobs


async def fetch_lever(
    client: httpx.AsyncClient,
    company: str,
    slug: str,
) -> list[RawJob]:
    """Fetch full job postings from a public Lever board (no API key required)."""
    url = f"https://api.lever.co/v0/postings/{slug}"
    resp = await client.get(url, params={"mode": "json"})
    resp.raise_for_status()

    jobs: list[RawJob] = []
    for item in resp.json():
        # Lever splits descriptions across plain intro, bullet lists, and closing text
        parts = [item.get("descriptionPlain", ""), item.get("additionalPlain", "")]
        for section in item.get("lists", []):
            parts.append(section.get("text", ""))
            parts.append(clean_html(section.get("content", "")))

        jobs.append(
            RawJob(
                source="Lever",
                company=company,
                title=item.get("text", "").strip(),
                location=item.get("categories", {}).get("location", "").strip(),
                url=item.get("hostedUrl", "").strip(),
                description="\n".join(p for p in parts if p),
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
    """Fetch job listings from Adzuna using the user's personal API credentials."""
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
        jobs.append(
            RawJob(
                source="Adzuna",
                company=item.get("company", {}).get("display_name", "Unknown").strip(),
                title=item.get("title", "").strip(),
                location=item.get("location", {}).get("display_name", "").strip(),
                url=item.get("redirect_url", "").strip(),
                description=clean_html(item.get("description", "")),
            )
        )
    return jobs


async def fetch_all_sources(
    config: dict[str, Any],
    location_query: str,
) -> tuple[list[RawJob], list[str]]:
    """
    Run all configured ATS boards and enabled API sources concurrently.

    Returns:
        (deduplicated_jobs, status_messages)
    """
    tasks: list[tuple[str, Any]] = []
    status: list[str] = []

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        # 1. Keyless public ATS boards from config.json
        for entry in config.get("ats_companies", []):
            provider = entry["provider"].lower()
            name = entry["name"]
            slug = entry["slug"]
            if provider == "greenhouse":
                tasks.append((f"Greenhouse:{name}", fetch_greenhouse(client, name, slug)))
            elif provider == "lever":
                tasks.append((f"Lever:{name}", fetch_lever(client, name, slug)))

        # 2. Optional Adzuna API (only runs if user configured their own .env keys)
        adzuna_id = os.getenv("ADZUNA_APP_ID", "").strip()
        adzuna_key = os.getenv("ADZUNA_APP_KEY", "").strip()
        adzuna_country = os.getenv("ADZUNA_COUNTRY", "us").strip() or "us"

        if adzuna_id and adzuna_key:
            for query in config.get("adzuna_queries", []):
                tasks.append(
                    (
                        f"Adzuna:{query}",
                        fetch_adzuna_query(
                            client, adzuna_id, adzuna_key, adzuna_country, query, location_query
                        ),
                    )
                )
        else:
            status.append("Adzuna: skipped (add ADZUNA_APP_ID & ADZUNA_APP_KEY to .env to enable)")

        results = await asyncio.gather(*(coro for _, coro in tasks), return_exceptions=True)

    # Deduplicate by URL while collecting concise per-source status notes
    seen_urls: set[str] = set()
    all_jobs: list[RawJob] = []
    ok_count = 0

    for (label, _), res in zip(tasks, results):
        if isinstance(res, Exception):
            status.append(f"{label}: error ({type(res).__name__})")
            continue
        ok_count += 1
        for job in res:
            if job.url and job.url not in seen_urls:
                seen_urls.add(job.url)
                all_jobs.append(job)

    status.insert(0, f"Fetched {len(all_jobs)} unique postings across {ok_count}/{len(tasks)} active feeds")
    return all_jobs, status