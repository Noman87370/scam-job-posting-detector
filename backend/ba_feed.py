"""Bundesagentur für Arbeit (BA) Jobsuche feed — second job source.

The BA runs Germany's largest job board (arbeitsagentur.de/jobsuche).
Its web app talks to a JSON API that is free to call with the web
app's own public client ID — no sign-up, no personal key:

  search:  GET /pc/v6/jobs
               (the old /pc/v4/jobs search now returns 403)
  details: GET /pc/v4/jobdetails/{base64(referenznummer)}

  header: X-API-Key: jobboerse-jobsuche   (public, not a secret)

The search response carries title, employer, location, publish date
and reference number, but no description — that lives on the details
endpoint, one request per job. Descriptions are therefore fetched
best-effort for a bounded number of jobs per refresh (BA_DETAIL_BUDGET)
and kept in a process-lifetime in-memory cache, so they accumulate
across refreshes. A job whose description was not fetched yet is still
listed, with an empty description and a link to the full posting.

This API is unofficial (no SLA): the BA can change or restrict it at
any time. A failure here never breaks the feed — get_feed() in
backend/feed.py treats a BA failure as "no BA jobs this refresh" and
keeps serving Arbeitnow listings.

Response shapes (community-documented, bundesAPI/jobsuche-api):
  search:  {"ergebnisliste": [{stellenangebotsTitel, firma,
             referenznummer, stellenlokationen: [{adresse: {plz, ort,
             region, land}}], veroeffentlichungszeitraum: {von},
             arbeitszeitVollzeit, homeofficemoeglich, ...}],
            "maxErgebnisse": N}
  details: {"stellenangebotsBeschreibung": "<p>...</p> (HTML)",
            "arbeitgeberdarstellung": "...", ...}
"""

import base64
import html
import logging
import re
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from .config import (
    BA_API_KEY,
    BA_DETAILS_API,
    BA_DETAIL_BUDGET,
    BA_DETAIL_TIMEOUT,
    BA_DETAIL_WORKERS,
    BA_MAX_PAGES,
    BA_PAGE_SIZE,
    BA_PUBLISHED_WITHIN_DAYS,
    BA_SEARCH_API,
    proxy_url,
)

logger = logging.getLogger(__name__)

SOURCE = "arbeitsagentur"


def _client(timeout: float) -> httpx.Client:
    # Same TLS/proxy handling as feed.fetch_arbeitnow: ssl context
    # honours SSL_CERT_FILE (TLS-intercepting egress proxy on this VM),
    # and the proxy URL is read explicitly because httpx's own env
    # parsing cannot handle bracketed IPv6 entries in no_proxy.
    return httpx.Client(
        timeout=timeout, follow_redirects=True, trust_env=False,
        proxy=proxy_url(), verify=ssl.create_default_context(),
        headers={"Accept": "application/json",
                 "User-Agent": "scam-job-detector/1.0",
                 "X-API-Key": BA_API_KEY},
    )


def fetch_ba(max_pages: int = BA_MAX_PAGES,
             page_size: int = BA_PAGE_SIZE) -> list[dict]:
    """Fetch up to max_pages of raw BA search items. Raises on upstream
    error. Only regular jobs (angebotsart=1) published within
    BA_PUBLISHED_WITHIN_DAYS days, no keyword filter (whole board)."""
    jobs: list[dict] = []
    with _client(10) as client:
        for page in range(1, max_pages + 1):
            resp = client.get(BA_SEARCH_API, params={
                "angebotsart": 1,
                "veroeffentlichtseit": BA_PUBLISHED_WITHIN_DAYS,
                "size": page_size,
                "page": page,
            })
            resp.raise_for_status()
            items = resp.json().get("ergebnisliste", []) or []
            if not items:
                break
            jobs.extend(items)
            if len(items) < page_size:
                break
    return jobs


def _clean_html(raw: str) -> str:
    """Strip tags and decode entities (BA descriptions are HTML, often
    with German entities such as &uuml;). Unlike feed.strip_html this
    decodes all entities instead of dropping a fixed few."""
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def fetch_ba_details(referenzen: list[str]) -> dict[str, str]:
    """Fetch full descriptions for the given reference numbers.

    Best-effort and never raises: a single job's failure (404 for a
    removed posting, timeout, bot filter) just leaves that job without
    a description. Returns {referenznummer: plain-text description}.
    """
    descriptions: dict[str, str] = {}

    def _one(ref: str) -> tuple[str, str] | None:
        try:
            encoded = quote(base64.b64encode(ref.encode()).decode(), safe="")
            with _client(BA_DETAIL_TIMEOUT) as client:
                resp = client.get(f"{BA_DETAILS_API}/{encoded}")
                resp.raise_for_status()
                text = resp.json().get("stellenangebotsBeschreibung") or ""
        except Exception:  # noqa: BLE001 — per-job failure, skip it
            logger.warning("BA job details fetch failed for %s", ref,
                           exc_info=True)
            return None
        return ref, _clean_html(text)

    with ThreadPoolExecutor(max_workers=BA_DETAIL_WORKERS) as pool:
        for result in pool.map(_one, referenzen):
            if result is not None:
                descriptions[result[0]] = result[1]
    return descriptions


# Process-lifetime cache of fetched descriptions, keyed by
# referenznummer: descriptions accumulate across refreshes (each
# refresh only fetches BA_DETAIL_BUDGET new ones).
_ba_descriptions: dict[str, str] = {}
_desc_lock = threading.Lock()


def clear_description_cache() -> None:
    """Drop the cached BA descriptions (tests only)."""
    with _desc_lock:
        _ba_descriptions.clear()


def _parse_posted_at(raw: dict) -> datetime | None:
    value = None
    period = raw.get("veroeffentlichungszeitraum") or {}
    if isinstance(period, dict):
        value = period.get("von")
    if not value:  # v4 field name, kept as a fallback
        value = raw.get("aktuelleVeroeffentlichungsdatum")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _ba_location(raw: dict) -> str:
    locations = raw.get("stellenlokationen") or []
    if not locations:
        return ""
    adresse = (locations[0] or {}).get("adresse") or {}
    return adresse.get("ort") or adresse.get("region") or ""


def _ba_land(raw: dict) -> str:
    locations = raw.get("stellenlokationen") or []
    if not locations:
        return ""
    adresse = (locations[0] or {}).get("adresse") or {}
    return adresse.get("land") or ""


def normalise_ba_jobs(raw_jobs: list[dict],
                      descriptions: dict[str, str] | None = None
                      ) -> list[dict]:
    """Map raw BA search items to the public job shape (same 10 fields
    as the Arbeitnow feed). Cross-border postings are skipped; the BA
    board is German, but it occasionally lists roles abroad."""
    # Lazy import: backend/feed.py imports this module at load time.
    from .feed import _norm, map_category

    descriptions = descriptions or {}
    jobs: list[dict] = []
    seen_ids: set[str] = set()
    seen_keys: set[tuple[str, str, str]] = set()
    for raw in raw_jobs:
        ref = str(raw.get("referenznummer") or "")
        if not ref or ref in seen_ids:
            continue
        seen_ids.add(ref)
        land = _ba_land(raw)
        if land and land.lower() not in ("deutschland", "germany", "de"):
            continue
        title = raw.get("stellenangebotsTitel") or ""
        company = raw.get("firma") or ""
        location = _ba_location(raw)
        norm_key = (_norm(title), _norm(company), _norm(location))
        if norm_key in seen_keys:
            continue
        seen_keys.add(norm_key)
        jobs.append({
            "id": f"{SOURCE}:{ref}",
            "source": SOURCE,
            "external_id": ref,
            "title": title,
            "company": company,
            "location": location,
            "url": ("https://www.arbeitsagentur.de/jobsuche/jobdetail/"
                    f"{ref}"),
            "description": descriptions.get(ref, ""),
            "category": map_category([], title),
            "posted_at": _parse_posted_at(raw),
        })
    return jobs


def fetch_ba_jobs() -> list[dict]:
    """One BA refresh: search, fetch descriptions for jobs missing
    them (bounded by BA_DETAIL_BUDGET per refresh), normalise.

    Raises only when the search itself fails; detail failures are
    swallowed inside fetch_ba_details (those jobs keep an empty
    description)."""
    raw = fetch_ba()
    refs: list[str] = []
    seen: set[str] = set()
    for item in raw:
        ref = str(item.get("referenznummer") or "")
        if ref and ref not in seen:
            seen.add(ref)
            refs.append(ref)
    with _desc_lock:
        missing = [r for r in refs if r not in _ba_descriptions]
        missing = missing[:BA_DETAIL_BUDGET]
        if missing:
            try:
                fetched = fetch_ba_details(missing)
            except Exception:  # noqa: BLE001 — details are best-effort
                logger.warning("BA job details fetch failed",
                               exc_info=True)
                fetched = {}
            _ba_descriptions.update(fetched)
        descriptions = {r: _ba_descriptions[r] for r in refs
                        if r in _ba_descriptions}
    return normalise_ba_jobs(raw, descriptions)
