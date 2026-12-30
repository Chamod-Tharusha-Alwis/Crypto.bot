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
    re.compile(r"\b(exchange|binance|coinbase|bybit|okx|kraken|bridge|protocol|network|chain|wallet|defi)\b.*\b(hack|hacked|exploit|exploited|drained|breach)\b", re.I),
    re.compile(r"\b(hack|hacked|exploit|exploited|drained|breach)\b.*\b(million|billion|stolen|halt|withdrawals|protocol|bridge|network|token|coin)\b", re.I),
    re.compile(r"\b(withdrawals?\s+halted|halted\s+withdrawals?|insolvent|insolvency|bankrupt|bankruptcy|chapter\s+11)\b", re.I),
    re.compile(r"\b(usdt|tether|usdc|stablecoin)\b.*\b(depeg|de-peg|frozen|collapse|insolvent)\b", re.I),
)

# Systemic/market-wide keywords that MUST pause ALL coins (never narrowed to a single coin)
_GLOBAL_SYSTEMIC_RE = re.compile(
    r"\b(exchange|binance|coinbase|bybit|okx|kraken|ftx|usdt|tether|usdc|stablecoin|"
    r"withdrawals?\s+halted|halted\s+withdrawals?|insolvent|insolvency|bankrupt|bankruptcy|"
    r"chapter\s+11|sec|cftc|doj|treasury|ofac|federal\s+reserve|fomc|crypto\s+ban|"
    r"bans?\s+crypto|outlaws?\s+crypto)\b",
    re.I,
)

# Known coin names / tickers -> Binance USDT-M symbol (for single-coin hack scoping)
_COIN_ALIASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(bitcoin|btc|btcusdt)\b", re.I), "BTCUSDT"),
    (re.compile(r"\b(ethereum|ether|eth|ethusdt)\b", re.I), "ETHUSDT"),
    (re.compile(r"\b(solana|sol|solusdt)\b", re.I), "SOLUSDT"),
    (re.compile(r"\b(ripple|xrp|xrpusdt)\b", re.I), "XRPUSDT"),
    (re.compile(r"\b(bnb|bnbusdt)\b", re.I), "BNBUSDT"),
    (re.compile(r"\b(dogecoin|doge|dogeusdt)\b", re.I), "DOGEUSDT"),
    (re.compile(r"\b(cardano|ada|adausdt)\b", re.I), "ADAUSDT"),
    (re.compile(r"\b(avalanche|avax|avaxusdt)\b", re.I), "AVAXUSDT"),
    (re.compile(r"\b(chainlink|linkusdt)\b", re.I), "LINKUSDT"),
    (re.compile(r"\b(polkadot|dotusdt)\b", re.I), "DOTUSDT"),
    (re.compile(r"\b(litecoin|ltc|ltcusdt)\b", re.I), "LTCUSDT"),
    (re.compile(r"\b(uniswap|uniusdt)\b", re.I), "UNIUSDT"),
    (re.compile(r"\b(arbitrum|arb|arbusdt)\b", re.I), "ARBUSDT"),
    (re.compile(r"\b(optimism|opusdt)\b", re.I), "OPUSDT"),
    (re.compile(r"\b(sui|suiusdt)\b", re.I), "SUIUSDT"),
    (re.compile(r"\b(aptos|apt|aptusdt)\b", re.I), "APTUSDT"),
    (re.compile(r"\b(nearusdt|near\s+protocol)\b", re.I), "NEARUSDT"),
    (re.compile(r"\b(cosmos|atomusdt)\b", re.I), "ATOMUSDT"),
    (re.compile(r"\b(aave|aaveusdt)\b", re.I), "AAVEUSDT"),
    (re.compile(r"\b(toncoin|tonusdt)\b", re.I), "TONUSDT"),
    (re.compile(r"\b(pepe|pepeusdt)\b", re.I), "PEPEUSDT"),
    (re.compile(r"\b(shiba|shib|shibusdt)\b", re.I), "SHIBUSDT"),
    (re.compile(r"\b(tron|trx|trxusdt)\b", re.I), "TRXUSDT"),
    (re.compile(r"\b(polygon|matic|polusdt)\b", re.I), "POLUSDT"),
    (re.compile(r"\b(fantom|ftm|ftmusdt)\b", re.I), "FTMUSDT"),
    (re.compile(r"\b(injective|inj|injusdt)\b", re.I), "INJUSDT"),
    (re.compile(r"\b(celestia|tia|tiausdt)\b", re.I), "TIAUSDT"),
    (re.compile(r"\b(filecoin|fil|filusdt)\b", re.I), "FILUSDT"),
    (re.compile(r"\b(hedera|hbar|hbarusdt)\b", re.I), "HBARUSDT"),
    (re.compile(r"\b(stellar|xlm|xlmusdt)\b", re.I), "XLMUSDT"),
)
_EXPLICIT_TICKER_RE = re.compile(r"(?:\$([A-Z]{2,10})\b|\b([A-Z]{2,10}USDT)\b)")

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
    scope: str = "global"  # "global" (market-wide) | "coin" (single-coin hack only)
    affected_symbols: tuple[str, ...] = ()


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


def extract_affected_coins_and_scope(
    title: str, summary: str = "", severity: str = "INFO"
) -> tuple[str, tuple[str, ...]]:
    """Determine whether a severe hack headline is market-wide ('global') or coin-specific ('coin').

    - Systemic/exchange/stablecoin/regulatory headlines ALWAYS return ('global', ()).
    - A SEVERE_HACK naming 1–2 specific coins without systemic keywords returns ('coin', (SYM, ...))
      so ONLY those coin(s) are paused instead of halting the entire market.
    """
    combined = f"{title} {summary}".strip()
    if severity != "SEVERE_HACK":
        return "global", ()
    if _GLOBAL_SYSTEMIC_RE.search(combined):
        return "global", ()

    found: list[str] = []
    for pat, sym in _COIN_ALIASES:
        if pat.search(combined) and sym not in found:
            found.append(sym)
    for m in _EXPLICIT_TICKER_RE.finditer(combined):
        raw = m.group(1) or m.group(2) or ""
        if raw in ("USD", "USDT", "USDC", "SEC", "CFTC", "DOJ", "FED", "CPI", "FOMC"):
            continue
        sym = raw if raw.endswith("USDT") else f"{raw}USDT"
        if sym not in found:
            found.append(sym)

    if 1 <= len(found) <= 2:
        return "coin", tuple(found)
    return "global", ()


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
        scope, affected = extract_affected_coins_and_scope(title, summary, sev)
        items.append(
            UntrustedNewsItem(
                source=source,
                title=title,
                summary=summary,
                published_utc=pub_dt,
                severity=sev,
                matched_rule=rule,
                scope=scope,
                affected_symbols=affected,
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
