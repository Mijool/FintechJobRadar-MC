"""
app.py - Locally hosted FastAPI server for Math + CS Job Radar.

- Makes zero external requests until you click "Search Jobs".
- Queries only broad, company-agnostic keyless boards (Indeed, Glassdoor, ZipRecruiter, Remotive, Himalayas).
- Supports specific cities, entire US states, or nationwide searches.
- Feeds live counts into the top-right Search Console dropdown.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from .matcher import FilterStats, filter_and_score_jobs, format_relative_age
from .sources import RawJob, SearchCriteria, build_google_xray_links, fetch_all_sources
from .storage import JobStorage

load_dotenv()

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parents[1] if PACKAGE_DIR.parent.name == "src" else PACKAGE_DIR
CONFIG_PATH = PACKAGE_DIR / "config.json"
DB_PATH = PROJECT_ROOT / "job_radar.db"
CACHE_TTL = int(os.getenv("CACHE_TTL_SECONDS", "900"))


def _resolve_asset_dir(folder_name: str) -> Path:
    local = PACKAGE_DIR / folder_name
    if local.is_dir():
        return local
    parent_sibling = PACKAGE_DIR.parent / folder_name
    return parent_sibling if parent_sibling.is_dir() else local


storage = JobStorage(DB_PATH)
app = FastAPI(title="Math + CS Job Radar")
app.mount("/static", StaticFiles(directory=_resolve_asset_dir("static")), name="static")
templates = Jinja2Templates(directory=_resolve_asset_dir("templates"))

_CACHE: dict[str, Any] = {
    "timestamp": 0.0,
    "key": None,
    "jobs": [],
    "feed_lines": [],
}


class StatusUpdatePayload(BaseModel):
    status: str


class JournalUpdatePayload(BaseModel):
    journal_note: str


def load_config() -> dict[str, Any]:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def _flatten_presets(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    flat: dict[str, dict[str, Any]] = {}
    for umbrella in config.get("preset_umbrellas", {}).values():
        for p_id, p_data in umbrella.get("presets", {}).items():
            flat[p_id] = p_data
    return flat


def _split_csv(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


async def get_jobs_for_search(
    config: dict[str, Any],
    criteria: SearchCriteria,
    force_refresh: bool = False,
) -> tuple[list[RawJob], list[str], bool]:
    now = time.time()
    cache_key = criteria.fetch_cache_key()
    is_fresh = (
        not force_refresh
        and _CACHE["key"] == cache_key
        and (now - _CACHE["timestamp"]) < CACHE_TTL
        and bool(_CACHE["jobs"])
    )
    if is_fresh:
        return _CACHE["jobs"], _CACHE["feed_lines"], True

    jobs, feed_lines, succeeded_keys = await fetch_all_sources(config, criteria)
    if succeeded_keys:
        storage.sync_fetched_jobs(jobs, succeeded_keys)

    _CACHE.update(
        {
            "timestamp": now,
            "key": cache_key,
            "jobs": jobs,
            "feed_lines": feed_lines,
        }
    )
    return jobs, feed_lines, False


@app.get("/", response_class=HTMLResponse)
async def index(
    request: Request,
    search: str | None = Query(default=None),
    refresh: bool = Query(default=False),
    preset: str = Query(default="cs_math"),
    search_seed: str | None = Query(default=None),
    skills: str | None = Query(default=None),
    archetypes: list[str] = Query(default=[]),
    target_year: str | None = Query(default=None),
    experience_level: str | None = Query(default=None),
    pay_floor: str = Query(default=""),
    max_age_days: int | None = Query(default=None),
    location: str | None = Query(default=None),
    exclude: str | None = Query(default=None),
    min_score: int | None = Query(default=None),
    status_filter: str = Query(default="all"),
    remote: str | None = Query(default=None),
    hide_expired: str | None = Query(default=None),
) -> HTMLResponse:
    config = load_config()
    defaults = config.get("defaults", {})
    flat_presets = _flatten_presets(config)
    has_submitted = search == "1"

    default_preset = flat_presets.get("cs_math") or next(iter(flat_presets.values()))

    active_skills_str = skills if skills is not None else default_preset["skills"]
    active_seed = search_seed if search_seed is not None else default_preset.get("search_seed", "")
    active_archetypes = archetypes if has_submitted else default_preset["archetypes"]
    active_exclude_str = exclude if exclude is not None else defaults.get("exclude_terms", "")
    active_location = (location if location is not None else defaults.get("location", "Chicago, IL")).strip()
    active_target_year = target_year or defaults.get("target_year", "2027")
    active_exp_level = experience_level if experience_level is not None else str(defaults.get("experience_level", "2"))
    active_max_age = min(max(1, max_age_days or int(defaults.get("max_age_days", 30))), 365)
    active_min_score = max(0, min(100, min_score if min_score is not None else int(defaults.get("min_score", 30))))

    criteria = SearchCriteria(
        skills=_split_csv(active_skills_str),
        archetypes=active_archetypes,
        target_year=active_target_year,
        experience_level=active_exp_level,
        search_seed=active_seed.strip(),
        pay_floor_raw=pay_floor.strip(),
        max_age_days=active_max_age,
        location=active_location,
        include_remote=True if not has_submitted else (remote == "true"),
        exclude_terms=_split_csv(active_exclude_str),
        min_score=active_min_score,
        status_filter=status_filter,
        hide_expired=(hide_expired == "true"),
    )

    xray = build_google_xray_links(criteria, config)
    matches = []
    feed_lines: list[str] = []
    stats = FilterStats()
    from_cache = False

    viewing_offline_saved = (not has_submitted) and (status_filter in {"saved", "applied"})

    if has_submitted or viewing_offline_saved:
        if has_submitted:
            live_jobs, feed_lines, from_cache = await get_jobs_for_search(
                config=config,
                criteria=criteria,
                force_refresh=refresh,
            )
        else:
            live_jobs = []
            feed_lines = ["Loaded Saved/Applied jobs from local history (no live boards queried)"]

        live_ids = {j.job_id for j in live_jobs}
        combined_jobs = list(live_jobs)
        for tracked_job in storage.get_tracked_jobs():
            if tracked_job.job_id not in live_ids:
                combined_jobs.append(tracked_job)

        states = storage.get_states_map()
        matches, stats = filter_and_score_jobs(combined_jobs, criteria, config, states)

    if has_submitted or viewing_offline_saved:
        cache_tag = " · cached" if from_cache else ""
        console_summary = f"Console: {stats.considered} jobs considered → {stats.shown} shown{cache_tag}"
    else:
        console_summary = "Console: 0 jobs considered (idle)"

    client_data = {
        m.job_id: {
            "title": m.title,
            "company": m.company,
            "score": m.score,
            "reasons": m.reasons,
            "journal_note": m.journal_note,
            "url": m.url,
            "apply_url": m.apply_url,
        }
        for m in matches
    }

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "config": config,
            "has_searched": has_submitted or viewing_offline_saved,
            "matches": matches,
            "console_summary": console_summary,
            "feed_lines": feed_lines,
            "filter_lines": stats.breakdown_lines() if (has_submitted or viewing_offline_saved) else [],
            "from_cache": from_cache,
            "tracked_counts": storage.count_tracked(),
            "xray": xray,
            "client_data_json": json.dumps(client_data, ensure_ascii=False).replace("</", "<\\/"),
            "presets_json": json.dumps(flat_presets, ensure_ascii=False).replace("</", "<\\/"),
            "form": {
                "preset": preset,
                "search_seed": active_seed,
                "skills": active_skills_str,
                "archetypes": active_archetypes,
                "target_year": active_target_year,
                "experience_level": active_exp_level,
                "pay_floor": pay_floor.strip(),
                "max_age_days": criteria.max_age_days,
                "location": active_location,
                "exclude": active_exclude_str,
                "min_score": active_min_score,
                "status_filter": status_filter,
                "remote": criteria.include_remote,
                "hide_expired": criteria.hide_expired,
            },
        },
    )


@app.post("/api/jobs/{job_id}/status")
async def api_update_status(job_id: str, payload: StatusUpdatePayload) -> JSONResponse:
    try:
        updated = storage.update_status(job_id, payload.status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="Job not found in local database.")

    status_age_text = ""
    if updated.status in {"saved", "applied"} and updated.status_updated_at:
        dur = format_relative_age(updated.status_updated_at, with_ago=False)
        status_age_text = f"In {updated.status.title()} {dur}"

    return JSONResponse(
        {
            "ok": True,
            "job_id": updated.job_id,
            "status": updated.status,
            "status_age_text": status_age_text,
            "counts": storage.count_tracked(),
        }
    )


@app.post("/api/jobs/{job_id}/journal")
async def api_update_journal(job_id: str, payload: JournalUpdatePayload) -> JSONResponse:
    updated = storage.update_journal(job_id, payload.journal_note)
    if updated is None:
        raise HTTPException(status_code=404, detail="Job not found in local database.")
    return JSONResponse(
        {
            "ok": True,
            "job_id": updated.job_id,
            "journal_note": updated.journal_note,
            "has_note": bool(updated.journal_note.strip()),
            "counts": storage.count_tracked(),
        }
    )
@app.get("/api/tracked")
async def api_get_tracked() -> JSONResponse:
    """Return all locally stored Saved, Applied, and Noted jobs for the Saved Jobs modal."""
    items: list[dict[str, Any]] = []
    for entry in storage.get_tracked_entries():
        snap = entry["snapshot"]
        posted_rel = format_relative_age(snap.get("posted_at"), with_ago=True)
        status_age_text = ""
        if entry["status"] in {"saved", "applied"} and entry["status_updated_at"]:
            dur = format_relative_age(entry["status_updated_at"], with_ago=False)
            status_age_text = f"In {entry['status'].title()} {dur}"

        items.append(
            {
                "job_id": entry["job_id"],
                "title": snap.get("title") or "Untitled Role",
                "company": snap.get("company") or "Unknown Company",
                "location": snap.get("location") or "Location not listed",
                "source": snap.get("source") or "",
                "url": snap.get("url") or "",
                "apply_url": snap.get("apply_url") or snap.get("url") or "",
                "salary_text": snap.get("salary_text") or "",
                "posted_age_text": f"Posted {posted_rel}" if posted_rel else "Date N/A",
                "status": entry["status"],
                "status_age_text": status_age_text,
                "journal_note": entry["journal_note"],
                "is_expired": entry["is_expired"],
            }
        )

    return JSONResponse({"items": items, "counts": storage.count_tracked()})