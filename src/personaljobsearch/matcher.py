"""
matcher.py - Filters, scores, and explains why each job matched the user's criteria.

Every displayed job includes a `reasons` list so you can immediately see:
- Which track and role keywords triggered
- Which Math/CS/Python/C# skills were found
- Which entry-point signals matched
- A direct sentence snippet from the posting containing a matched keyword
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from .sources import RawJob


@dataclass(slots=True)
class MatchedJob:
    """Scored job ready for template rendering."""
    url: str
    title: str
    company: str
    location: str
    source: str
    score: int
    reasons: list[str]


def extract_snippet(description: str, terms: list[str], max_len: int = 200) -> str | None:
    """Pull the first sentence from the job description that contains a matched term."""
    if not description or not terms:
        return None
    sentences = re.split(r"(?<=[.!?])\s+|\n+", description)
    for sentence in sentences:
        cleaned = " ".join(sentence.split())
        if len(cleaned) < 25:
            continue
        lower_s = cleaned.lower()
        if any(term.lower() in lower_s for term in terms):
            return cleaned if len(cleaned) <= max_len else cleaned[: max_len - 3].rstrip() + "..."
    return None


def matches_location(job_location: str, location_filter: str, include_remote: bool, defaults: list[str]) -> bool:
    """Check whether a posting matches the user's location box or remote preference."""
    loc = job_location.lower()
    if include_remote and "remote" in loc:
        return True
    if not location_filter.strip():
        return any(token in loc for token in defaults)

    # Split "Chicago, IL" -> check "chicago" or full string
    primary_city = location_filter.split(",")[0].strip().lower()
    return primary_city in loc or location_filter.strip().lower() in loc


def filter_and_score_jobs(
    jobs: list[RawJob],
    config: dict[str, Any],
    track_id: str = "all",
    role_id: str = "all",
    entry_point_id: str = "all_entry",
    location_filter: str = "",
    include_remote: bool = True,
    min_score: int = 25,
) -> list[MatchedJob]:
    """Score all jobs against config.json rules and return sorted matches with bullet reasons."""
    tracks = config["tracks"]
    entry_cfg = config["entry_points"].get(entry_point_id, config["entry_points"]["all_entry"])
    senior_patterns = [re.compile(p, re.IGNORECASE) for p in config.get("senior_title_patterns", [])]
    entry_patterns = [re.compile(p, re.IGNORECASE) for p in entry_cfg.get("boost_patterns", [])]

    # Collect only the tracks/roles currently selected in the UI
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
        if not matches_location(
            job.location, location_filter, include_remote, config.get("location_keywords", [])
        ):
            continue

        title_l = job.title.lower()
        full_text = f"{job.title}\n{job.description}"
        full_l = full_text.lower()

        # Hard filter senior titles when an early-career entry point is chosen
        if entry_cfg.get("exclude_senior", False):
            if any(pat.search(title_l) for pat in senior_patterns):
                continue

        score = 0
        reasons: list[str] = []
        snippet_terms: list[str] = []

        # 1. Track & Job Title Keyword Matching
        role_matched = False
        for track_label, role_label, keywords in active_roles:
            title_hits = [kw for kw in keywords if kw in title_l]
            desc_hits = [kw for kw in keywords if kw in full_l and kw not in title_hits]

            if title_hits or desc_hits:
                role_matched = True
                score += len(title_hits) * 24 + len(desc_hits) * 8
                hit_summary = ", ".join(f'"{k}"' for k in (title_hits + desc_hits)[:4])
                reasons.append(f"Role fit ({role_label}): matched {hit_summary}")
                snippet_terms.extend(title_hits + desc_hits)

        # If the user picked a specific track or role, require at least one hit in that scope
        if (track_id != "all" or role_id != "all") and not role_matched:
            continue

        # 2. Entry Point Matching
        entry_hits: list[str] = []
        for pat in entry_patterns:
            m = pat.search(full_text)
            if m:
                entry_hits.append(m.group(0))

        if entry_cfg.get("require_match", False) and not entry_hits:
            continue

        if entry_hits:
            score += 14
            unique_hits = list(dict.fromkeys(h.lower() for h in entry_hits))[:4]
            reasons.append(f"Entry point ({entry_cfg['label']}): detected {', '.join(unique_hits)}")

        # 3. Core Skills (Python, C#/.NET, SQL, Math/Stats)
        matched_skills: list[str] = []
        for skill in config.get("core_skills", []):
            if re.search(skill["pattern"], full_text, re.IGNORECASE):
                score += int(skill["weight"])
                matched_skills.append(skill["label"])
                snippet_terms.append(skill["label"].split("/")[0].strip())

        if matched_skills:
            reasons.append(f"Technical & math stack: {', '.join(matched_skills)}")

        # 4. Pull one concrete sentence from the description showing context
        snippet = extract_snippet(job.description, snippet_terms)
        if snippet:
            reasons.append(f'Description excerpt: "{snippet}"')

        final_score = min(100, score)
        if final_score >= min_score and reasons:
            matched_results.append(
                MatchedJob(
                    url=job.url,
                    title=job.title,
                    company=job.company,
                    location=job.location or "Location not listed",
                    source=job.source,
                    score=final_score,
                    reasons=reasons,
                )
            )

    return sorted(matched_results, key=lambda j: j.score, reverse=True)