"""Signal pollers: RSS parsing, incremental cursor, dedup, chain survival."""

from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

from sqlalchemy import select, text

from dispatch.models import Account, Signal, SignalSourceConfig, Task
from dispatch.signal_sources.funding_rss import FundingRssSource, parse_funding_title
from dispatch.signals import SOURCE_REGISTRY, SignalEvent, register_source
from dispatch.tasks.poll_signal_source import (
    handle_poll_signal_source,
    on_task_dead,
    seed_signal_pollers,
)

RSS_SAMPLE = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <title>Funding News</title>
  <item>
    <title>Acme Robotics raises $30M Series B to scale warehouse automation</title>
    <link>https://news.example.com/acme-series-b</link>
    <guid>acme-series-b</guid>
    <pubDate>Mon, 08 Jun 2026 09:00:00 GMT</pubDate>
  </item>
  <item>
    <title>Globex lands $5M seed round</title>
    <link>https://news.example.com/globex-seed</link>
    <guid>globex-seed</guid>
    <pubDate>Sun, 07 Jun 2026 12:00:00 GMT</pubDate>
  </item>
  <item>
    <title>Opinion: why fundraising is hard</title>
    <guid>opinion-1</guid>
    <pubDate>Sun, 07 Jun 2026 13:00:00 GMT</pubDate>
  </item>
</channel></rss>"""


def test_parse_funding_title():
    parsed = parse_funding_title("Acme Robotics raises $30M Series B to scale")
    assert parsed["company"] == "Acme Robotics"
    assert parsed["amount_usd"] == 30_000_000
    assert parsed["round"] == "series b"
    assert parse_funding_title("Opinion: why fundraising is hard") is None


def _mock_rss_get(*args, **kwargs):
    response = MagicMock()
    response.text = RSS_SAMPLE
    response.raise_for_status = MagicMock()
    return response


def test_funding_rss_fetch_maps_domains_and_advances_cursor():
    source = FundingRssSource()
    config = {
        "feed_url": "https://feeds.example.com/funding.rss",
        "domain_map": {"acme robotics": "acme.io"},
    }
    with patch("dispatch.signal_sources.funding_rss.httpx.get", side_effect=_mock_rss_get):
        events, cursor = source.fetch(config, {})

    assert len(events) == 2  # the opinion piece didn't parse as funding
    by_company = {e.company_name: e for e in events}
    assert by_company["Acme Robotics"].domain == "acme.io"  # curated map hit
    assert by_company["Globex"].domain is None  # unmapped -> unattached signal
    assert by_company["Acme Robotics"].payload["amount_usd"] == 30_000_000
    assert cursor["last_pub_at"].startswith("2026-06-08")
    assert set(cursor["seen_guids"]) >= {"acme-series-b", "globex-seed"}

    # Second fetch with the advanced cursor is fully incremental: nothing new.
    with patch("dispatch.signal_sources.funding_rss.httpx.get", side_effect=_mock_rss_get):
        events2, cursor2 = source.fetch(config, cursor)
    assert events2 == []
    assert cursor2["last_pub_at"] == cursor["last_pub_at"]


class _FixtureSource:
    """Registry test double emitting a fixed event once per cursor value."""

    source_type = "fixture_source"

    def fetch(self, config: dict[str, Any], cursor: dict[str, Any]):
        generation = cursor.get("generation", 0)
        if generation >= 1:
            return [], cursor
        from datetime import datetime, timezone

        event = SignalEvent(
            signal_type="news",
            source="fixture_source",
            dedup_key=f"fixture:{config.get('tag', 'x')}",
            event_at=datetime.now(timezone.utc),
            domain="acme.io",
            company_name="Acme Robotics",
        )
        return [event], {"generation": 1}


register_source(_FixtureSource())


def test_poll_task_records_signals_advances_cursor_and_reschedules(session):
    source = SignalSourceConfig(
        name="fixture", source_type="fixture_source", config={"tag": "a"},
        poll_interval_minutes=30,
    )
    session.add(source)
    session.commit()

    handle_poll_signal_source(session, {"source_id": str(source.id)})
    session.commit()
    session.expire_all()

    # Signal recorded, account upserted, cursor advanced.
    assert session.execute(select(text("count(*)")).select_from(Signal)).scalar_one() == 1
    assert session.execute(select(Account.domain)).scalar_one() == "acme.io"
    assert session.get(SignalSourceConfig, source.id).cursor == {"generation": 1}

    # The chain rescheduled itself ~30 minutes out.
    next_poll = session.execute(
        select(Task).where(Task.task_type == "poll_signal_source", Task.status == "pending")
    ).scalar_one()
    now = session.execute(text("SELECT now()")).scalar_one()
    assert timedelta(minutes=29) <= next_poll.run_at - now <= timedelta(minutes=31)

    # Re-running the poll is a dedup no-op (cursor already advanced).
    handle_poll_signal_source(session, {"source_id": str(source.id)})
    session.commit()
    assert session.execute(select(text("count(*)")).select_from(Signal)).scalar_one() == 1


def test_dead_poll_reseeds_chain(session):
    source = SignalSourceConfig(name="fragile", source_type="fixture_source")
    session.add(source)
    session.commit()
    on_task_dead(session, {"source_id": str(source.id)}, "feed exploded")
    session.commit()
    pending = session.execute(
        select(Task).where(Task.task_type == "poll_signal_source", Task.status == "pending")
    ).scalars().all()
    assert len(pending) == 1


def test_disabled_source_stops_chain(session):
    source = SignalSourceConfig(name="off", source_type="fixture_source", enabled=False)
    session.add(source)
    session.commit()
    handle_poll_signal_source(session, {"source_id": str(source.id)})
    session.commit()
    count = session.execute(select(text("count(*)")).select_from(Task)).scalar_one()
    assert count == 0  # no reschedule, no fetch


def test_seed_signal_pollers_seeds_enabled_only(session):
    session.add(SignalSourceConfig(name="on1", source_type="fixture_source"))
    session.add(SignalSourceConfig(name="off1", source_type="fixture_source", enabled=False))
    session.commit()
    seed_signal_pollers(session)
    session.commit()
    count = session.execute(
        select(text("count(*)")).select_from(Task)
    ).scalar_one()
    assert count == 1
