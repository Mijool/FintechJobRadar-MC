"""
app.py - Locally hosted FastAPI interface for searching and filtering Math + CS jobs.

Run locally:
    uv run uvicorn app:app --reload
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .matcher import filter_and_score_jobs
from .sources import RawJob, fetch_all_sources

# Load user-specific keys from .env (kept out of GitHub via .gitignore)
load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
CACHE_TTL = int(os.getenv("CACHE_TTL_SECONDS", "900"))

app = FastAPI(title="Math + CS Job Radar")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")

# Simple in-memory cache so UI filter changes are instant and do not burn API quota
_CACHE: dict[str, Any] = {
    "timestamp": 0.0,
    "location_query": "",
    "jobs": [],
    "status": [],
}


def load_config() -> dict[str, Any]:
    """Read config.json fresh on every request so edits apply immediately."""
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


async def get_jobs_cached(
    config: dict[str, Any],
    location_query: str,
    force_refresh: bool = False,
) -> tuple[list[RawJob], list[str], bool]:
    """Return cached raw jobs if fresh, otherwise crawl all enabled sources."""
    now = time.time()
    is_fresh = (
        not force_refresh
        and (now - _CACHE["timestamp"]) < CACHE_TTL
        and _CACHE["location_query"].lower() == location_query.lower()
        and bool(_CACHE["jobs"])
    )
    if is_fresh:
        return _CACHE["jobs"], _CACHE["status"], True

    jobs, status = await fetch_all_sources(config, location_query)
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
    remote: bool = Query(default=True),
    min_score: int = Query(default=25, ge=0, le=100),
    refresh: bool = Query(default=False),
) -> HTMLResponse:
    """Render the filter form and vertical list of matched jobs."""
    config = load_config()
    active_location = location.strip() or config.get("default_location", "Chicago, IL")

    raw_jobs, source_status, from_cache = await get_jobs_cached(
        config=config,
        location_query=active_location,
        force_refresh=refresh,
    )

    # Reset role filter if the user switched to a track that does not contain that role
    if track != "all" and role != "all":
        valid_roles = config["tracks"].get(track, {}).get("roles", {})
        if role not in valid_roles:
            role = "all"

    matches = filter_and_score_jobs(
        jobs=raw_jobs,
        config=config,
        track_id=track,
        role_id=role,
        entry_point_id=entry_point,
        location_filter=active_location,
        include_remote=remote,
        min_score=min_score,
    )

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "config": config,
            "matches": matches,
            "source_status": source_status,
            "from_cache": from_cache,
            "selected": {
                "track": track,
                "role": role,
                "entry_point": entry_point,
                "location": active_location,
                "remote": remote,
                "min_score": min_score,
            },
        },
    )