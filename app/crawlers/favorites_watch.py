"""
app/crawlers/favorites_watch.py
Wraps app.favorites_watch.research as a normal crawler: one OpenAI
web_search call per favorite venue/artist (app/dashboard/venue_groups.csv,
artists.csv), looking for a specific, dated, sourced upcoming show. Once
converted to this raw-event-dict shape, it flows through the exact same
normalize/reconcile/confidence pipeline as every other crawler -- there's
no separate favorites-only database or dashboard path.

Findings without a real performer name (venue-only Tier 1 hits like "a
special one-off show at this venue") fall back to the venue's own name as
the performer field rather than being dropped, so they still show up
somewhere on the dashboard instead of silently disappearing.
"""
import logging

from app.crawlers.sowal import extract_performer_from_description
from app.local_clock import local_date

logger = logging.getLogger(__name__)

MONDAY = 0

# Findings a human has reviewed and rejected, so the weekly search can't
# re-add them. Each entry is (date, venue substring, performer substring,
# source URL), case-insensitive; a finding matching on date + venue +
# performer, OR on the exact source URL, is dropped. Rejected 2026-12-08
# against North Beach Social's own December lineup carousel:
REJECTED_FINDINGS: tuple[tuple[str, str, str, str], ...] = (
    # sowal "Ronni Kay open mic night" listing for a Wednesday; the venue's
    # card has Matt McCarty's Jazz Jam that night (open mic is Mondays).
    ("2026-12-16", "north beach social", "ronni kay",
     "https://sowal.com/south-walton-events/ronni-kay-open-mic-night-at-north-beach-social-0-187-353-886-748-784-656-534"),
    # stayhappening "Sydne's 60th" listing; the venue's card has Black Creek
    # String Band on 12/26 and 12/27 as "Special Event, Details TBA".
    ("2026-12-27", "north beach social", "black creek string band",
     "https://stayhappening.com/e/sydnes-60th-at-north-beach-social-public-event-E2IT0083FJD"),
)


def _is_rejected(ev: dict) -> bool:
    url = (ev.get("url") or "").strip()
    venue = (ev.get("venue") or "").lower()
    performer = (ev.get("performer") or "").lower()
    for date, venue_sub, performer_sub, rejected_url in REJECTED_FINDINGS:
        if url and url == rejected_url:
            return True
        if ev.get("date") == date and venue_sub in venue and performer_sub in performer:
            return True
    return False


class FavoritesWatchCrawler:
    name = "favorites_watch"

    def fetch(self) -> list[dict]:
        # Runs weekly instead of daily -- one OpenAI web_search call per
        # favorite, every day, was the primary driver of this project's
        # OpenAI cost (confirmed 2026-08-01). The main pipeline itself still
        # runs daily via cron-job.org for the free scrapers (SoWal, AJ's
        # Grayton, ...); this crawler just no-ops on every day but Monday.
        if local_date().weekday() != MONDAY:
            logger.info("[FavoritesWatchCrawler] skipped -- runs Monday mornings only")
            return []

        from app.dashboard.render import _favorite_performer_names, _favorite_venue_names
        from app.favorites_watch.research import research_all_favorites

        venue_names = _favorite_venue_names()
        performer_names = _favorite_performer_names()
        findings = research_all_favorites(venue_names, performer_names)

        events = []
        for f in findings:
            performer_raw = f.get("performer") or f["favorite_name"]
            # The research model sometimes returns the venue's own promo title
            # verbatim ("Late Night Music with Stranger Boy") instead of just
            # the act's name -- confirmed live, where this duplicated a clean
            # "Stranger Boy" identity already reported by the ajs_grayton
            # crawler under a different identity_key. Reuse the same "with X"
            # extractor ajs_grayton.py applies to its own raw titles.
            performer = extract_performer_from_description(performer_raw) or performer_raw
            venue = f.get("venue") or f["favorite_name"]
            events.append({
                "name": f"{performer} at {venue}",
                "performer": performer,
                "venue": venue,
                "date": f["date"],
                "time_start": f.get("time"),
                "time_end": None,
                "stage": None,
                "url": f["source_url"],
                "source": "favorites_watch",
                "observation_type": "ai_web_search",
            })
        kept = [e for e in events if not _is_rejected(e)]
        if len(kept) != len(events):
            logger.info("[FavoritesWatchCrawler] dropped %d previously rejected finding(s)",
                        len(events) - len(kept))
        return kept
