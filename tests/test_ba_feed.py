"""BA (Bundesagentur für Arbeit) Jobsuche feed tests: mapping, the
per-job details fetch, the per-refresh description budget, merging
with the Arbeitnow feed, and failure tolerance (one source down never
breaks the feed; both down is still a 503 with no cache).

No live network: httpx.Client is faked, or fetch_ba / fetch_ba_details
are monkeypatched. The conftest fixture stubs feed.fetch_ba_jobs to
[] by default, so tests that need BA data override it.
"""

from datetime import datetime, timezone

import httpx
import pytest

import backend.ba_feed as ba_feed
import backend.feed as feed
from backend.feed import UpstreamUnavailable
from tests.test_feed import SAMPLE_RAW


def _ba_item(ref, title="Werkstudent Data Science (m/w/d)",
             company="Acme GmbH", ort="Nürnberg", land="Deutschland",
             von="2026-11-27"):
    return {
        "stellenangebotsTitel": title,
        "firma": company,
        "referenznummer": ref,
        "stellenlokationen": [{"adresse": {
            "plz": "90411", "ort": ort, "region": "Bayern",
            "land": land}}],
        "veroeffentlichungszeitraum": {"von": von},
        "arbeitszeitVollzeit": False,
        "homeofficemoeglich": True,
    }


SAMPLE_BA_RAW = [
    _ba_item("10000-1234567890-S"),
    # Cross-border posting (Austria): skipped.
    _ba_item("10000-0987654321-S", title="Pflegefachkraft (m/w/d)",
             company="Klinik Wien", ort="Wien", land="Österreich",
             von="2026-11-26"),
    # Missing location and publish date: tolerated.
    {
        "stellenangebotsTitel": "Aushilfe Lager",
        "firma": "Logistik AG",
        "referenznummer": "10000-1111111111-S",
        "stellenlokationen": [],
        "veroeffentlichungszeitraum": {},
    },
    # Same reference as the first row: an in-feed duplicate.
    _ba_item("10000-1234567890-S"),
]


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _fake_client_class(responses):
    """httpx.Client replacement serving canned payloads in order and
    recording (url, params) calls on the class."""
    class FakeClient:
        calls = []

        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None):
            FakeClient.calls.append((url, params))
            payload = responses[min(len(FakeClient.calls) - 1,
                                    len(responses) - 1)]
            if isinstance(payload, Exception):
                raise payload
            return _FakeResponse(payload)

    FakeClient.calls = []
    return FakeClient


def test_clean_html_decodes_entities():
    assert ba_feed._clean_html(
        "<p>Gr&uuml;&szlig;e aus M&uuml;nchen</p>"
    ) == "Grüße aus München"
    assert ba_feed._clean_html("a&nbsp;b &amp; c") == "a b & c"


def test_normalise_ba_jobs_maps_fields():
    jobs = ba_feed.normalise_ba_jobs(
        SAMPLE_BA_RAW,
        {"10000-1234567890-S": "Analyse data in Nürnberg."})
    assert [j["external_id"] for j in jobs] == [
        "10000-1234567890-S", "10000-1111111111-S"]
    job = jobs[0]
    assert job["id"] == "arbeitsagentur:10000-1234567890-S"
    assert job["source"] == "arbeitsagentur"
    assert job["title"] == "Werkstudent Data Science (m/w/d)"
    assert job["company"] == "Acme GmbH"
    assert job["location"] == "Nürnberg"
    assert job["url"] == ("https://www.arbeitsagentur.de/jobsuche/"
                          "jobdetail/10000-1234567890-S")
    assert job["description"] == "Analyse data in Nürnberg."
    assert job["category"] == "Werkstudent"
    assert job["posted_at"] == datetime(2026, 11, 27, tzinfo=timezone.utc)
    assert set(job.keys()) == {
        "id", "source", "external_id", "title", "company", "location",
        "url", "description", "category", "posted_at",
    }
    # No description fetched for the third job; location/date missing.
    assert jobs[1]["description"] == ""
    assert jobs[1]["location"] == ""
    assert jobs[1]["posted_at"] is None


def test_parse_posted_at_handles_datetime_and_missing():
    assert ba_feed._parse_posted_at(
        {"veroeffentlichungszeitraum": {"von": "2026-11-27T08:30:00Z"}}
    ) == datetime(2026, 11, 27, 8, 30, tzinfo=timezone.utc)
    assert ba_feed._parse_posted_at(
        {"aktuelleVeroeffentlichungsdatum": "2026-11-20"}
    ) == datetime(2026, 11, 20, tzinfo=timezone.utc)
    assert ba_feed._parse_posted_at({}) is None
    assert ba_feed._parse_posted_at(
        {"veroeffentlichungszeitraum": {"von": "not-a-date"}}
    ) is None


def test_fetch_ba_search_params_and_paging(monkeypatch):
    page1 = {"ergebnisliste": [_ba_item(f"ref-{i}") for i in range(100)],
             "maxErgebnisse": 150}
    page2 = {"ergebnisliste": [_ba_item("ref-last")],
             "maxErgebnisse": 150}
    fake = _fake_client_class([page1, page2])
    monkeypatch.setattr(httpx, "Client", fake)
    jobs = ba_feed.fetch_ba(max_pages=2, page_size=100)
    assert len(jobs) == 101
    assert len(fake.calls) == 2  # short second page stops the loop
    url, params = fake.calls[0]
    assert url == ba_feed.BA_SEARCH_API
    assert params["angebotsart"] == 1
    assert params["veroeffentlichtseit"] == 14
    assert params["size"] == 100
    assert params["page"] == 1
    assert fake.calls[1][1]["page"] == 2


def test_fetch_ba_stops_on_short_first_page(monkeypatch):
    fake = _fake_client_class([
        {"ergebnisliste": [_ba_item("ref-1")], "maxErgebnisse": 1}])
    monkeypatch.setattr(httpx, "Client", fake)
    assert len(ba_feed.fetch_ba(max_pages=3, page_size=100)) == 1
    assert len(fake.calls) == 1


def test_fetch_ba_details_skips_failures(monkeypatch):
    good = {"stellenangebotsBeschreibung":
            "<p>Gr&uuml;&szlig;e aus M&uuml;nchen</p>"}
    fake = _fake_client_class([
        good,
        httpx.ConnectError("connection refused", request=None),
    ])
    monkeypatch.setattr(httpx, "Client", fake)
    result = ba_feed.fetch_ba_details(["ref-good", "ref-bad"])
    assert result == {"ref-good": "Grüße aus München"}


def test_fetch_ba_jobs_respects_detail_budget(monkeypatch):
    seen_refs = []
    monkeypatch.setattr(ba_feed, "fetch_ba",
                        lambda max_pages=2, page_size=100: SAMPLE_BA_RAW)

    def fake_details(refs):
        seen_refs.extend(refs)
        return {r: f"Description for {r}" for r in refs}

    monkeypatch.setattr(ba_feed, "fetch_ba_details", fake_details)
    monkeypatch.setattr(ba_feed, "BA_DETAIL_BUDGET", 1)
    jobs = ba_feed.fetch_ba_jobs()
    # Only the first missing reference got a description fetch.
    assert seen_refs == ["10000-1234567890-S"]
    assert jobs[0]["description"] == (
        "Description for 10000-1234567890-S")
    assert jobs[1]["description"] == ""
    # A second refresh reuses the cached description (the next missing
    # reference — the Wien posting, skipped later by normalise — is the
    # only new fetch).
    seen_refs.clear()
    jobs = ba_feed.fetch_ba_jobs()
    assert seen_refs == ["10000-0987654321-S"]
    assert jobs[0]["description"] == (
        "Description for 10000-1234567890-S")


def test_fetch_ba_jobs_raises_when_search_fails(monkeypatch):
    def broken(max_pages=2, page_size=100):
        raise httpx.ConnectError("connection refused", request=None)

    monkeypatch.setattr(ba_feed, "fetch_ba", broken)
    with pytest.raises(httpx.ConnectError):
        ba_feed.fetch_ba_jobs()


def test_merge_dedupes_across_sources():
    an_jobs = feed.normalise_jobs(SAMPLE_RAW)
    ba_jobs = ba_feed.normalise_ba_jobs([
        # Same normalised title/company/location as the Arbeitnow row.
        _ba_item("10000-9999999999-S", title="Werkstudent Data",
                 company="Acme GmbH", ort="Berlin, Germany",
                 von="2026-11-27"),
    ])
    merged = feed._merge_feeds(an_jobs, ba_jobs)
    # Arbeitnow wins; the BA duplicate is dropped.
    assert [j["id"] for j in merged] == [
        "arbeitnow:job-berlin-1", "arbeitnow:job-remote-1"]


def test_get_feed_serves_ba_when_arbeitnow_down(monkeypatch):
    def broken(max_pages=3):
        raise httpx.ConnectError("connection refused", request=None)

    ba_jobs = ba_feed.normalise_ba_jobs(
        SAMPLE_BA_RAW, {"10000-1234567890-S": "Analyse data."})
    monkeypatch.setattr(feed, "fetch_arbeitnow", broken)
    monkeypatch.setattr(feed, "fetch_ba_jobs", lambda: ba_jobs)
    result = feed.get_feed()
    assert len(result["jobs"]) == 2
    assert result["jobs"][0]["source"] == "arbeitsagentur"
    assert result["upstream_ok"] is False  # primary source is down
    assert result["stale"] is False


def test_get_feed_serves_arbeitnow_when_ba_down(monkeypatch):
    def broken():
        raise httpx.ConnectError("connection refused", request=None)

    monkeypatch.setattr(feed, "fetch_arbeitnow",
                        lambda max_pages=3: SAMPLE_RAW)
    monkeypatch.setattr(feed, "fetch_ba_jobs", broken)
    result = feed.get_feed()
    assert len(result["jobs"]) == 2
    assert result["upstream_ok"] is True
    assert result["stale"] is False


def test_get_feed_raises_when_both_down(monkeypatch):
    def broken(*a, **k):
        raise httpx.ConnectError("connection refused", request=None)

    monkeypatch.setattr(feed, "fetch_arbeitnow", broken)
    monkeypatch.setattr(feed, "fetch_ba_jobs", broken)
    with pytest.raises(UpstreamUnavailable):
        feed.get_feed()
