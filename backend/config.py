"""Configuration — everything comes from environment variables.

There is no database: the job feed is fetched server-side from the
Arbeitnow API and the Bundesagentur für Arbeit Jobsuche API on demand
and held in an in-memory cache (see backend/feed.py and
backend/ba_feed.py). No secrets are ever committed; see .env.example.
"""

import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(BASE_DIR)

MODEL_DIR = os.environ.get("MODEL_DIR", os.path.join(ROOT_DIR, "model"))
FRONTEND_DIR = os.environ.get(
    "FRONTEND_DIR", os.path.join(BASE_DIR, "static")
)
ARBEITNOW_API = "https://www.arbeitnow.com/api/job-board-api"
# At most this many Arbeitnow pages (300 jobs each) per upstream fetch.
ARBEITNOW_MAX_PAGES = int(os.environ.get("ARBEITNOW_MAX_PAGES", "3"))
# In-memory feed cache lifetime, in seconds (default 10 minutes).
FEED_CACHE_TTL_SECONDS = int(os.environ.get("FEED_CACHE_TTL_SECONDS", "600"))

# Bundesagentur für Arbeit Jobsuche API (second feed source). The key
# is the BA web app's own public client ID, not a secret — no sign-up.
BA_SEARCH_API = ("https://rest.arbeitsagentur.de/jobboerse/"
                 "jobsuche-service/pc/v6/jobs")
BA_DETAILS_API = ("https://rest.arbeitsagentur.de/jobboerse/"
                  "jobsuche-service/pc/v4/jobdetails")
BA_API_KEY = "jobboerse-jobsuche"
# At most this many BA search pages (BA_PAGE_SIZE jobs each) per fetch.
BA_MAX_PAGES = int(os.environ.get("BA_MAX_PAGES", "2"))
BA_PAGE_SIZE = int(os.environ.get("BA_PAGE_SIZE", "100"))
# Only BA postings published within this many days.
BA_PUBLISHED_WITHIN_DAYS = int(os.environ.get("BA_PUBLISHED_WITHIN_DAYS",
                                               "14"))
# At most this many job descriptions fetched from the BA details
# endpoint per refresh (one request per job); the rest keep an empty
# description until a later refresh.
BA_DETAIL_BUDGET = int(os.environ.get("BA_DETAIL_BUDGET", "60"))
BA_DETAIL_WORKERS = int(os.environ.get("BA_DETAIL_WORKERS", "8"))
BA_DETAIL_TIMEOUT = float(os.environ.get("BA_DETAIL_TIMEOUT", "5"))


def proxy_url():
    """Proxy URL from the environment, if one is configured.

    httpx's own environment-proxy parsing cannot handle bracketed IPv6
    entries in no_proxy (e.g. "[::1]" raises InvalidURL "Invalid port:
    ':1]'"), so we read the proxy URL explicitly and disable trust_env.
    Without a proxy configured (production), this returns None and the
    client connects directly.
    """
    return (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
            or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy"))
