"""
app.py - Locally hosted FastAPI interface for Math + CS Job Radar.

Features:
- Auto-detects `static/` and `templates/` inside `src/personaljobsearch/` or `src/`
- Hot-reloads `config.json` on every request
- Caches feed pulls in memory (`CACHE_TTL_SECONDS`) while syncing state to SQLite (`job_radar.db`)
- Exposes JSON endpoints for instant status changes and journal note editing without page reload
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

from .matcher import filter_and_score_jobs, format_relative_age
from .sources import RawJob, fetch_all_sources
from .storage import JobStorage

# Load user-specific API keys from root `.env` (kept out of GitHub via `.gitignore`)
load_dotenv()

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parents[1] if PACKAGE_DIR.parent.name == "src" else PACKAGE_DIR
CONFIG_PATH = PACKAGE_DIR / "config.json"
DB_PATH = PROJECT_ROOT / "job_radar.db"
CACHE_TTL = int(os.getenv("CACHE_TTL_SECONDS", "900"))


def _resolve_asset_dir(folder_name: str) -> Path:
    """Locate `static/` or `templates/` in `src/personaljobsearch/` or fallback to `src/`."""
    local = PACKAGE_DIR / folder_name
    if local.is_dir():
        return local
    parent_sibling = PACKAGE_DIR.parent / folder_name
    if parent_sibling.is_dir():
        return parent_sibling
    return local


STATIC_DIR = _resolve_asset_dir("static")
TEMPLATES_DIR = _resolve_asset_dir("templates")

storage = JobStorage(DB_PATH)
app = FastAPI(title="Math + CS Job Radar")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=TEMPLATES_DIR)

# In-memory feed cache so UI filter clicks stay instant and preserve user API quota
_CACHE: dict[str, Any] = {
    "timestamp": 0.0,
    "location_query": "",
    "jobs": [],
    "status": [],
}


class StatusUpdatePayload(BaseModel):
    status: str  # 'none' | 'saved' | 'applied'


class JournalUpdatePayload(BaseModel):
    journal_note: str


def load_config() -> dict[str, Any]:
    """Read config.json fresh on every request so edits apply on browser refresh."""
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


async def get_jobs_cached(
    config: dict[str, Any],
    location_query: str,
    force_refresh: bool = False,
) -> tuple[list[RawJob], list[str], bool]:
    """Return cached raw jobs if fresh; otherwise fetch feeds and sync SQLite expiration state."""
    now = time.time()
    is_fresh = (
        not force_refresh
        and (now - _CACHE["timestamp"]) < CACHE_TTL
        and _CACHE["location_query"].lower() == location_query.lower()
        and bool(_CACHE["jobs"])
    )
    if is_fresh:
        return _CACHE["jobs"], _CACHE["status"], True

    jobs, status, succeeded_keys = await fetch_all_sources(config, location_query)
    if succeeded_keys:
        storage.sync_fetched_jobs(jobs, succeeded_keys)

    _CACHE.update(
        {
            "timestamp": now,
            "location_query": location_query,
            "jobs": jobs,
            "status": status,
        }
    )
    return jobs, status, False


@app.get("/", response_class=HTMLResponse)
async def index(
    request: Request,
    track: str = Query(default="all"),
    role: str = Query(default="all"),
    entry_point: str = Query(default="all_entry"),
    location: str = Query(default=""),
    min_score: int = Query(default=25, ge=0, le=100),
    status_filter: str = Query(default="all"),
    remote: str | None = Query(default=None),
    hide_expired: str | None = Query(default=None),
    submitted: str | None = Query(default=None),
    refresh: bool = Query(default=False),
) -> HTMLResponse:
    """Render the filter controls and responsive dark-mode job card grid."""
    config = load_config()
    active_location = location.strip() or config.get("default_location", "Chicago, IL")

    # Handle HTML checkboxes cleanly: default `remote=True` on first load, respect unchecked on submit
    include_remote = True if submitted is None else (remote == "true")
    should_hide_expired = hide_expired == "true"

    live_jobs, source_status, from_cache = await get_jobs_cached(
        config=config,
        location_query=active_location,
        force_refresh=refresh,
    )

    # Merge expired Saved/Applied/Noted snapshots so user tracking history is never lost
    live_ids = {j.job_id for j in live_jobs}
    combined_jobs = list(live_jobs)
    for expired_job in storage.get_tracked_expired_jobs():
        if expired_job.job_id not in live_ids:
            combined_jobs.append(expired_job)

    if track != "all" and role != "all":
        valid_roles = config["tracks"].get(track, {}).get("roles", {})
        if role not in valid_roles:
            role = "all"

    states = storage.get_states_map()
    matches = filter_and_score_jobs(
        jobs=combined_jobs,
        config=config,
        states=states,
        track_id=track,
        role_id=role,
        entry_point_id=entry_point,
        location_filter=active_location,
        include_remote=include_remote,
        min_score=min_score,
        status_filter=status_filter,
        hide_expired=should_hide_expired,
    )

    # Compact per-job JSON payload for the Journal and Why-Matched modals (escapes `</` safely)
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
    client_data_json = json.dumps(client_data, ensure_ascii=False).replace("</", "<\\/")

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "config": config,
            "matches": matches,
            "source_status": source_status,
            "from_cache": from_cache,
            "client_data_json": client_data_json,
            "selected": {
                "track": track,
                "role": role,
                "entry_point": entry_point,
                "location": active_location,
                "remote": include_remote,
                "min_score": min_score,
                "status_filter": status_filter,
                "hide_expired": should_hide_expired,
            },
        },
    )


@app.post("/api/jobs/{job_id}/status")
async def api_update_status(job_id: str, payload: StatusUpdatePayload) -> JSONResponse:
    """Persist status (`none`, `saved`, `applied`) and return updated relative status age."""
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
        }
    )


@app.post("/api/jobs/{job_id}/journal")
async def api_update_journal(job_id: str, payload: JournalUpdatePayload) -> JSONResponse:
    """Persist personal journal notes for a job without reloading the page."""
    updated = storage.update_journal(job_id, payload.journal_note)
    if updated is None:
        raise HTTPException(status_code=404, detail="Job not found in local database.")

    return JSONResponse(
        {
            "ok": True,
            "job_id": updated.job_id,
            "journal_note": updated.journal_note,
            "has_note": bool(updated.journal_note.strip()),
        }
    )