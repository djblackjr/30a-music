"""
tests/test_favorites_watch.py
Tests for the pure logic in app.favorites_watch: parsing the research
model's JSON response, and filtering the main pipeline's new/changed
events down to favorites_watch's own findings for the push-notification
step. No network/API calls -- send_notification is monkeypatched.
"""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.crawlers.favorites_watch import FavoritesWatchCrawler
from app.favorites_watch import pipeline_notify
from app.favorites_watch import research
from app.favorites_watch.research import _parse_response, _source_year_mismatch


def _event(performer, venue, date="2026-08-03", time_start="7PM", source="favorites_watch"):
    return {"performer": performer, "venue": venue, "date": date, "time_start": time_start, "source": source}


def _capture_notifications(monkeypatch):
    sent = []
    monkeypatch.setattr(pipeline_notify, "send_notification", lambda title, message: sent.append((title, message)) or True)
    return sent


def test_parse_response_accepts_clean_json():
    raw = '{"found": true, "performer": "Stevie Monce", "venue": "Shades", "date": "2026-08-03", "time": "12-3PM", "source_url": "https://30a.com/x"}'
    result = _parse_response(raw)
    assert result["date"] == "2026-08-03"


def test_parse_response_strips_markdown_fences():
    raw = '```json\n{"found": true, "performer": "X", "venue": "Y", "date": "2026-08-03", "time": null, "source_url": "https://example.com"}\n```'
    result = _parse_response(raw)
    assert result is not None
    assert result["venue"] == "Y"


def test_parse_response_returns_none_when_not_found():
    raw = '{"found": false, "performer": null, "venue": null, "date": null, "time": null, "source_url": null}'
    assert _parse_response(raw) is None


def test_parse_response_drops_finding_missing_date_or_source():
    # A "found: true" result missing the date or source URL fails the Tier 1
    # bar just as much as a straightforward "not found" -- see research.py's
    # prompt, which requires both a real date and a real source URL.
    missing_date = '{"found": true, "performer": "X", "venue": "Y", "date": null, "time": "7PM", "source_url": "https://example.com"}'
    missing_source = '{"found": true, "performer": "X", "venue": "Y", "date": "2026-08-03", "time": "7PM", "source_url": null}'
    assert _parse_response(missing_date) is None
    assert _parse_response(missing_source) is None


def test_parse_response_drops_a_link_description_masquerading_as_a_source_url():
    # Confirmed live against the real model: it sometimes returns a prose
    # description of a link instead of an actual URL (e.g. "link to event on
    # 30a.com listing Wednesday, August 12 2026") despite the prompt asking
    # for a real http(s):// URL. A truthiness check alone let that through.
    raw = (
        '{"found": true, "performer": "X", "venue": "Y", "date": "2026-08-03", "time": "7PM", '
        '"source_url": "link to event on 30a.com \\"X @ Y\\" listing Wednesday, August 3 2026"}'
    )
    assert _parse_response(raw) is None


def test_parse_response_returns_none_on_garbage():
    assert _parse_response("not json at all") is None


# --- source-page year verification --------------------------------------

class _FakeResponse:
    def __init__(self, text, status=200):
        self.text = text
        self.status_code = status

    def raise_for_status(self):
        pass


def test_source_year_mismatch_catches_a_stale_page(monkeypatch):
    # Confirmed live: a real, still-live 30a.com page for a one-time 2023
    # event, with no visible year in its body text, fooled the research
    # model into dating it to the current year ("Killer Robot @ Chiringo").
    body = '{"@type":"Event","startDate":"2023-10-27T17:00:00-05:00"}'
    monkeypatch.setattr(research.requests, "get", lambda *a, **k: _FakeResponse(body))
    assert _source_year_mismatch("https://30a.com/events/x/", "2026-10-27") is True


def test_source_year_mismatch_allows_a_matching_page(monkeypatch):
    body = '{"@type":"Event","startDate":"2026-10-27T17:00:00-05:00"}'
    monkeypatch.setattr(research.requests, "get", lambda *a, **k: _FakeResponse(body))
    assert _source_year_mismatch("https://30a.com/events/x/", "2026-10-27") is False


def test_source_year_mismatch_fails_open_with_no_structured_date(monkeypatch):
    monkeypatch.setattr(research.requests, "get", lambda *a, **k: _FakeResponse("<html>no json-ld here</html>"))
    assert _source_year_mismatch("https://30a.com/events/x/", "2026-10-27") is False


def test_source_year_mismatch_fails_open_on_network_error(monkeypatch):
    def _raise(*a, **k):
        raise OSError("boom")
    monkeypatch.setattr(research.requests, "get", _raise)
    assert _source_year_mismatch("https://30a.com/events/x/", "2026-10-27") is False


def test_research_favorite_drops_a_stale_page_finding(monkeypatch):
    raw = (
        '{"found": true, "performer": "Killer Robot", "venue": "Chiringo", '
        '"date": "2026-10-27", "time": "5:00 PM", '
        '"source_url": "https://30a.com/events/happy-hour-pop-up-chiringo/"}'
    )

    class _FakeOutput:
        output_text = raw

    monkeypatch.setattr(research, "_client", lambda: type(
        "FakeClient", (), {"responses": type("R", (), {"create": staticmethod(lambda **k: _FakeOutput())})()}
    )())
    monkeypatch.setattr(
        research.requests, "get",
        lambda *a, **k: _FakeResponse('{"startDate":"2023-10-27T17:00:00-05:00"}'),
    )
    assert research.research_favorite("Chiringo", "a venue") is None


def test_notify_ignores_new_events_from_other_crawlers_even_at_a_favorite_venue(monkeypatch):
    # Confirmed live: filtering by venue/performer name alone (regardless of
    # source) produced a 165-event notification on its first real run, since
    # SoWal/AJ's Grayton/etc. surface dozens of ordinary bookings a day at
    # popular favorite venues. Only favorites_watch's own findings qualify.
    sent = _capture_notifications(monkeypatch)
    changes = {"new": [_event("Some Rando", "LaGrange Bayou", source="sowal")], "changed": []}
    assert pipeline_notify.notify_favorites_changes(changes) is False
    assert sent == []


def test_notify_fires_for_a_new_favorites_watch_finding(monkeypatch):
    sent = _capture_notifications(monkeypatch)
    changes = {"new": [_event("Stevie Monce", "LaGrange Bayou")], "changed": []}
    assert pipeline_notify.notify_favorites_changes(changes) is True
    assert len(sent) == 1
    assert "Stevie Monce" in sent[0][1] and "LaGrange Bayou" in sent[0][1]


def test_notify_reports_changed_events_using_the_after_state(monkeypatch):
    sent = _capture_notifications(monkeypatch)
    changes = {
        "new": [],
        "changed": [{"before": _event("X", "LaGrange Bayou", date="2026-08-03"),
                     "after": _event("X", "LaGrange Bayou", date="2026-08-10")}],
    }
    assert pipeline_notify.notify_favorites_changes(changes) is True
    assert "2026-08-10" in sent[0][1]


def test_notify_ignores_changed_events_from_other_crawlers(monkeypatch):
    sent = _capture_notifications(monkeypatch)
    changes = {
        "new": [],
        "changed": [{"before": _event("X", "LaGrange Bayou", date="2026-08-03", source="ajs_grayton"),
                     "after": _event("X", "LaGrange Bayou", date="2026-08-10", source="ajs_grayton")}],
    }
    assert pipeline_notify.notify_favorites_changes(changes) is False
    assert sent == []


def test_notify_truncates_a_long_list_instead_of_producing_an_oversized_message(monkeypatch):
    # ntfy.sh silently turns an oversized message into an unreadable file
    # attachment rather than a real push (confirmed live) -- MAX_LINES keeps
    # this from happening even if something upstream ever misbehaves again.
    sent = _capture_notifications(monkeypatch)
    many = [_event(f"Artist {i}", "LaGrange Bayou", date=f"2026-08-{i:02d}") for i in range(1, 31)]
    changes = {"new": many, "changed": []}
    assert pipeline_notify.notify_favorites_changes(changes) is True
    lines = sent[0][1].splitlines()
    assert len(lines) == pipeline_notify.MAX_LINES + 1
    assert "more" in lines[-1]


# --- weekly cadence -----------------------------------------------------

def test_crawler_skips_on_non_monday(monkeypatch):
    # One OpenAI web_search call per favorite, every day, was the primary
    # driver of this project's OpenAI cost (confirmed 2026-08-01) -- the
    # crawler now only actually researches on Monday, and must not import
    # research.py (which requires OPENAI_API_KEY) on any other day.
    monkeypatch.setattr(
        "app.crawlers.favorites_watch.local_date", lambda: date(2026, 8, 4),  # Tuesday
    )
    assert FavoritesWatchCrawler().fetch() == []


def test_crawler_runs_on_monday(monkeypatch):
    monkeypatch.setattr(
        "app.crawlers.favorites_watch.local_date", lambda: date(2026, 8, 3),  # Monday
    )
    monkeypatch.setattr(
        "app.dashboard.render._favorite_venue_names", lambda: ["Test Venue"]
    )
    monkeypatch.setattr(
        "app.dashboard.render._favorite_performer_names", lambda: []
    )
    monkeypatch.setattr(
        "app.favorites_watch.research.research_all_favorites", lambda venues, performers: []
    )
    assert FavoritesWatchCrawler().fetch() == []


def test_crawler_strips_venue_promo_title_down_to_the_performer_name(monkeypatch):
    # Confirmed live: the research model returned "Late Night Music with
    # Stranger Boy" as the performer field, which saved under a different
    # identity_key than the clean "Stranger Boy" already reported by the
    # ajs_grayton crawler -- producing two dashboard cards for one show.
    monkeypatch.setattr(
        "app.crawlers.favorites_watch.local_date", lambda: date(2026, 8, 3),  # Monday
    )
    monkeypatch.setattr("app.dashboard.render._favorite_venue_names", lambda: ["AJ's Grayton Beach"])
    monkeypatch.setattr("app.dashboard.render._favorite_performer_names", lambda: [])
    monkeypatch.setattr(
        "app.favorites_watch.research.research_all_favorites",
        lambda venues, performers: [{
            "favorite_name": "AJ's Grayton Beach",
            "performer": "Late Night Music with Stranger Boy",
            "venue": "AJ's Grayton Beach",
            "date": "2026-08-01",
            "time": "9:00 PM",
            "source_url": "https://example.com",
        }],
    )
    events = FavoritesWatchCrawler().fetch()
    assert len(events) == 1
    assert events[0]["performer"] == "Stranger Boy"


def test_rejected_findings_are_dropped():
    from app.crawlers.favorites_watch import _is_rejected
    # Matches on date + venue + performer, even with a different URL/venue spelling.
    assert _is_rejected({"date": "2026-12-16", "venue": "North Beach Social, Santa Rosa",
                         "performer": "Ronni Kay Open Mic", "url": "https://example.com/x"})
    # Matches on the exact rejected URL alone.
    assert _is_rejected({"date": "2026-12-28", "venue": "?", "performer": "?",
                         "url": "https://stayhappening.com/e/sydnes-60th-at-north-beach-social-public-event-E2IT0083FJD"})
    # A different date for the same act/venue is kept.
    assert not _is_rejected({"date": "2026-12-26", "venue": "North Beach Social",
                             "performer": "Black Creek String Band", "url": None})
