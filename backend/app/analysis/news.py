"""Untrusted RSS news reader for CoinDesk, Decrypt, and the Federal Reserve.

STRICT SECURITY BOUNDARY:
- News content is treated exclusively as UNTRUSTED READ-ONLY DATA.
- This module has ZERO references to trading execution, risk settings, or bot configuration.
- It only parses sanitized plain-text headlines and applies deterministic severity rules
  to inform the Market Safety Filter (TRADE / REDUCE / PAUSE).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import re
import xml.etree.ElementTree as ET

import httpx

RSS_FEEDS: dict[str, str] = {
    "coindesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "decrypt": "https://decrypt.co/feed",
    "federal_reserve": "https://www.federalreserve.gov/feeds/press_all.xml",
}

MAX_RSS_BYTES: int = 2 * 1024 * 1024  # 2 MB hard cap per feed
_TAG_RE = re.compile(r"<[^>]+>")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")

# Deterministic severity patterns (no LLM execution -> immune to prompt injection)
SEVERE_HACK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(exchange|binance|coinbase|bybit|okx|kraken|bridge|protocol)\b.*\b(hack|hacked|exploit|exploited|drained|breach)\b", re.I),
    re.compile(r"\b(hack|hacked|exploit|drained)\b.*\b(million|billion|stolen|halt|withdrawals)\b", re.I),
    re.compile(r"\b(withdrawals?\s+halted|halted\s+withdrawals?|insolvent|insolvency|bankrupt|bankruptcy|chapter\s+11)\b", re.I),
    re.compile(r"\b(usdt|tether|usdc|stablecoin)\b.*\b(depeg|de-peg|frozen|collapse|insolvent)\b", re.I),
)

SEVERE_REGULATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(sec|cftc|doj|treasury|ofac)\b.*\b(sues|sued|charges|charged|indicts|indicted|seizes|sanctions|enforcement\s+action|ban)\b", re.I),
    re.compile(r"\b(emergency\s+rate|emergency\s+fomc|intermeeting\s+rate|federal\s+reserve\s+emergency)\b", re.I),
    re.compile(r"\b(crypto\s+ban|bans?\s+crypto|bans?\s+bitcoin|outlaws?\s+crypto)\b", re.I),
)

CAUTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(sec|cftc|federal\s+reserve|fomc|inflation|cpi|recession|tariff|sanction)\b.*\b(warning|probe|investigation|delay|spike|surge|shock)\b", re.I),
    re.compile(r"\b(outage|degraded|flash\s+crash|liquidation\s+cascade)\b", re.I),
)


@dataclass(frozen=True)
class UntrustedNewsItem:
    source: str
    title: str
    summary: str
    published_utc: datetime | None
    severity: str  # "SEVERE_HACK", "SEVERE_REGULATION", "CAUTION", "INFO"
    matched_rule: str | None = None


@dataclass(frozen=True)
class NewsFeedSnapshot:
    fetched_at_utc: datetime
    feeds_succeeded: list[str] = field(default_factory=list)
    feeds_failed: dict[str, str] = field(default_factory=dict)
    items: list[UntrustedNewsItem] = field(default_factory=list)


def _sanitize_untrusted_text(raw: str | None, max_len: int = 240) -> str:
    if not raw:
        return ""
    text = _TAG_RE.sub(" ", raw)
    text = _CTRL_RE.sub(" ", text)
    text = " ".join(text.split())
    return text[:max_len]


def _parse_rss_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = raw.strip()
    try:
        dt = parsedate_to_datetime(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def classify_untrusted_headline(title: str, summary: str = "") -> tuple[str, str | None]:
    """Deterministic classification of untrusted news text into severity bucket."""
    combined = f"{title} {summary}".strip()
    for pat in SEVERE_HACK_PATTERNS:
        if pat.search(combined):
            return "SEVERE_HACK", pat.pattern
    for pat in SEVERE_REGULATION_PATTERNS:
        if pat.search(combined):
            return "SEVERE_REGULATION", pat.pattern
    for pat in CAUTION_PATTERNS:
        if pat.search(combined):
            return "CAUTION", pat.pattern
    return "INFO", None


def parse_rss_xml(source: str, xml_bytes: bytes, max_items: int = 25) -> list[UntrustedNewsItem]:
    """Safely parse untrusted RSS/Atom XML bytes into sanitized plain-text UntrustedNewsItem records."""
    if len(xml_bytes) > MAX_RSS_BYTES:
        xml_bytes = xml_bytes[:MAX_RSS_BYTES]
    # Refuse XML entity expansion attacks before parsing
    head_upper = xml_bytes[:4096].upper()
    if b"<!ENTITY" in head_upper:
        raise ValueError(f"Rejected unsafe XML entity declaration in feed {source!r}.")

    root = ET.fromstring(xml_bytes)
    items: list[UntrustedNewsItem] = []

    # Support both RSS 2.0 (<item>) and Atom (<entry>)
    nodes = root.findall(".//item")
    if not nodes:
        nodes = root.findall(".//{http://www.w3.org/2005/Atom}entry")

    for node in nodes[:max_items]:
        title_el = node.find("title")
        if title_el is None:
            title_el = node.find("{http://www.w3.org/2005/Atom}title")
        desc_el = node.find("description")
        if desc_el is None:
            desc_el = node.find("{http://www.w3.org/2005/Atom}summary")
        pub_el = node.find("pubDate")
        if pub_el is None:
            pub_el = node.find("{http://www.w3.org/2005/Atom}updated")
        if pub_el is None:
            pub_el = node.find("{http://www.w3.org/2005/Atom}published")

        title = _sanitize_untrusted_text(title_el.text if title_el is not None else "", max_len=200)
        summary = _sanitize_untrusted_text(desc_el.text if desc_el is not None else "", max_len=240)
        if not title:
            continue

        pub_dt = _parse_rss_datetime(pub_el.text if pub_el is not None else None)
        sev, rule = classify_untrusted_headline(title, summary)
        items.append(
            UntrustedNewsItem(
                source=source,
                title=title,
                summary=summary,
                published_utc=pub_dt,
                severity=sev,
                matched_rule=rule,
            )
        )
    return items


def fetch_untrusted_news_snapshot(
    feeds: dict[str, str] | None = None,
    now_utc: datetime | None = None,
    http_client: httpx.Client | None = None,
) -> NewsFeedSnapshot:
    """Fetch CoinDesk, Decrypt, and Federal Reserve RSS feeds as read-only untrusted data."""
    target_feeds = feeds or RSS_FEEDS
    now = now_utc or datetime.now(timezone.utc)
    succeeded: list[str] = []
    failed: dict[str, str] = {}
    all_items: list[UntrustedNewsItem] = []

    owns_client = http_client is None
    client = http_client or httpx.Client(
        timeout=10.0,
        follow_redirects=True,
        headers={"User-Agent": "AlgoTradingDemoSafetyFilter/1.0"},
    )
    try:
        for name, url in target_feeds.items():
            try:
                resp = client.get(url)
                resp.raise_for_status()
                parsed = parse_rss_xml(name, resp.content)
                all_items.extend(parsed)
                succeeded.append(name)
            except Exception as exc:
                failed[name] = _sanitize_untrusted_text(str(exc), max_len=160)
    finally:
        if owns_client:
            client.close()

    all_items.sort(
        key=lambda x: x.published_utc or datetime(1970, 1, 1, tzinfo=timezone.utc),
        reverse=True,
    )
    return NewsFeedSnapshot(
        fetched_at_utc=now,
        feeds_succeeded=succeeded,
        feeds_failed=failed,
        items=all_items,
    )


def filter_recent_items(
    snapshot: NewsFeedSnapshot,
    now_utc: datetime,
    lookback_hours: int = 6,
) -> list[UntrustedNewsItem]:
    cutoff = now_utc - timedelta(hours=lookback_hours)
    return [
        it
        for it in snapshot.items
        if it.published_utc is None or it.published_utc >= cutoff
    ]
