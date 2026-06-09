"""Funding-news RSS signal source (checkpoint 2B — the easiest free source).

Official feeds only; this is deliberately fragile-tolerant: a malformed item is
skipped, a dead feed fails the poll task (which retries with backoff) without
taking the queue down.

The honest limitation: an RSS headline gives a company *name*, not a domain.
Name->domain resolution is itself entity resolution and needs a data provider;
until then a curated `domain_map` in the source config bridges known names, and
unmapped companies are recorded as unattached signals (payload kept, no account
chain) so nothing is silently lost.
"""

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from dispatch.signals import SignalEvent, register_source

# "Acme Robotics raises $30M Series B" / "Globex lands $5M seed round"
_FUNDING_RE = re.compile(
    r"^(?P<company>.+?)\s+(?:raises|raised|lands|secures|closes|nabs|gets)\s+"
    r"\$?(?P<amount>[\d.,]+)\s*(?P<unit>[mbk])?\b",
    re.IGNORECASE,
)
_ROUND_RE = re.compile(r"\b(pre-seed|seed|series [a-f]|growth)\b", re.IGNORECASE)

_UNIT_MULTIPLIER = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def parse_funding_title(title: str) -> dict[str, Any] | None:
    match = _FUNDING_RE.search(title.strip())
    if not match:
        return None
    amount_raw = match.group("amount").replace(",", "")
    try:
        amount = float(amount_raw) * _UNIT_MULTIPLIER.get((match.group("unit") or "").lower(), 1)
    except ValueError:
        amount = None
    round_match = _ROUND_RE.search(title)
    return {
        "company": match.group("company").strip(),
        "amount_usd": amount,
        "round": round_match.group(1).lower() if round_match else None,
    }


def _parse_pubdate(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class FundingRssSource:
    source_type = "funding_rss"

    def fetch(
        self, config: dict[str, Any], cursor: dict[str, Any]
    ) -> tuple[list[SignalEvent], dict[str, Any]]:
        feed_url = config["feed_url"]
        domain_map = {k.lower(): v for k, v in config.get("domain_map", {}).items()}
        seen_guids = set(cursor.get("seen_guids", []))
        last_seen = cursor.get("last_pub_at")
        last_seen_at = datetime.fromisoformat(last_seen) if last_seen else None

        response = httpx.get(feed_url, timeout=30, follow_redirects=True)
        response.raise_for_status()
        root = ET.fromstring(response.text)

        events: list[SignalEvent] = []
        newest = last_seen_at
        new_guids = set(seen_guids)
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            guid = (item.findtext("guid") or item.findtext("link") or title).strip()
            pub_at = _parse_pubdate(item.findtext("pubDate")) or datetime.now(timezone.utc)
            if guid in seen_guids:
                continue
            if last_seen_at is not None and pub_at <= last_seen_at:
                continue
            parsed = parse_funding_title(title)
            if parsed is None:
                continue
            company = parsed["company"]
            events.append(
                SignalEvent(
                    signal_type="funding",
                    source=f"funding_rss:{feed_url}",
                    dedup_key=f"funding_rss:{guid}",
                    event_at=pub_at,
                    domain=domain_map.get(company.lower()),
                    company_name=company,
                    strength=1.0,
                    payload={**parsed, "title": title, "link": item.findtext("link")},
                )
            )
            new_guids.add(guid)
            if newest is None or pub_at > newest:
                newest = pub_at

        new_cursor = {
            "last_pub_at": newest.isoformat() if newest else None,
            # bounded window so the cursor doesn't grow forever
            "seen_guids": sorted(new_guids)[-200:],
        }
        return events, new_cursor


register_source(FundingRssSource())
