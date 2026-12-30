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
    re.compile(
        r"\b(exchange|binance|coinbase|bybit|okx|kraken|kucoin|bitget|gate\.io|huobi|htx|"
        r"bitfinex|gemini|upbit|bithumb|bitstamp|mexc|deribit|wazirx|ftx|poloniex|bitmart|"
        r"bridge|protocol|network|chain|wallet|defi)\b.*\b(hack|hacked|exploit|exploited|drained|breach)\b",
        re.I,
    ),
    re.compile(r"\b(hack|hacked|exploit|exploited|drained|breach)\b.*\b(million|billion|stolen|halt|withdrawals|protocol|bridge|network|token|coin|exchange)\b", re.I),
    re.compile(r"\b(withdrawals?\s+halted|halted\s+withdrawals?|insolvent|insolvency|bankrupt|bankruptcy|chapter\s+11)\b", re.I),
    re.compile(r"\b(usdt|tether|usdc|stablecoin)\b.*\b(depeg|de-peg|frozen|collapse|insolvent)\b", re.I),
)

# Binance or market-wide systemic crises -> MUST trigger global PAUSE
_BINANCE_OR_MARKET_WIDE_RE = re.compile(
    r"\b(binance|usdt|tether|usdc|stablecoin|"
    r"sec|cftc|doj|treasury|ofac|federal\s+reserve|fomc|crypto\s+ban|"
    r"bans?\s+crypto|outlaws?\s+crypto)\b",
    re.I,
)

# Other (non-Binance) crypto exchanges -> hack/breach/outage triggers REDUCE (NOT PAUSE!)
_OTHER_EXCHANGE_RE = re.compile(
    r"\b(coinbase|bybit|okx|kraken|kucoin|bitget|gate\.io|huobi|htx|bitfinex|"
    r"gemini|upbit|bithumb|bitstamp|mexc|deribit|wazirx|ftx|mt\.?\s*gox|"
    r"poloniex|cryptopia|bitmart|crypto\.com)\b",
    re.I,
)

# Generic exchange-wide crisis without naming a specific non-Binance exchange -> global PAUSE
_GENERIC_EXCHANGE_CRISIS_RE = re.compile(
    r"\b(exchange|withdrawals?\s+halted|halted\s+withdrawals?|insolvent|insolvency|bankrupt|bankruptcy|chapter\s+11)\b",
    re.I,
)

_DAYS_AGO_RE = re.compile(r"\b(\d{1,3})\s+days?\s+ago\b", re.I)
_HOURS_AGO_RE = re.compile(r"\b(\d{1,3})\s+hours?\s+ago\b", re.I)
_WEEKS_AGO_RE = re.compile(r"\b(\d{1,2})\s+weeks?\s+ago\b|\blast\s+week\b", re.I)
_MONTHS_AGO_RE = re.compile(r"\b(\d{1,2})\s+months?\s+ago\b|\blast\s+month\b", re.I)
_LAST_YEAR_RE = re.compile(r"\blast\s+year\b|\b(\d{1,2})\s+years?\s+ago\b", re.I)
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_MONTH_DATE_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(\d{1,2})(?:,?\s+(20\d{2}))?\b",
    re.I,
)
_HISTORICAL_YEAR_RE = re.compile(r"\b(201\d|202\d)\b")
_MONTH_MAP: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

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
    scope: str = "global"  # "global" (Binance/market-wide PAUSE) | "other_exchange" (REDUCE) | "coin" (single-coin PAUSE)
    affected_symbols: tuple[str, ...] = ()
    incident_utc: datetime | None = None
    fingerprint: str | None = None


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
    """Classify a severe headline into:
    - ('global', ()): Binance or market-wide systemic/regulatory emergency -> PAUSE all
    - ('other_exchange', ()): Another exchange's hack (e.g. Bybit, Coinbase, Kraken) -> REDUCE
    - ('coin', (SYM, ...)): Single-coin hack/exploit -> PAUSE ONLY that coin
    """
    combined = f"{title} {summary}".strip()
    if severity != "SEVERE_HACK":
        return "global", ()

    # 1. Binance or systemic stablecoin/regulatory emergency ALWAYS triggers global PAUSE
    if _BINANCE_OR_MARKET_WIDE_RE.search(combined):
        return "global", ()

    # 2. Another exchange's hack triggers REDUCE (not PAUSE!)
    if _OTHER_EXCHANGE_RE.search(combined):
        return "other_exchange", ()

    # 3. Generic unspecified exchange-wide crisis -> global PAUSE
    if _GENERIC_EXCHANGE_CRISIS_RE.search(combined):
        return "global", ()

    # 4. Single-coin hack -> pause ONLY the named coin(s)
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


def extract_incident_datetime(
    title: str,
    summary: str,
    published_utc: datetime | None,
    now_utc: datetime | None = None,
) -> datetime | None:
    """Infer the actual incident timestamp from headline/summary text when it references an older event.

    Prevents follow-up articles or retrospectives (e.g. '3 days ago', 'last week', '2024 hack')
    from restarting the 24h safety filter window.
    """
    ref = published_utc or now_utc or datetime.now(timezone.utc)
    ref = ref.astimezone(timezone.utc) if ref.tzinfo else ref.replace(tzinfo=timezone.utc)
    combined = f"{title} {summary}".strip()
    candidates: list[datetime] = []

    if published_utc is not None:
        p = published_utc.astimezone(timezone.utc) if published_utc.tzinfo else published_utc.replace(tzinfo=timezone.utc)
        candidates.append(p)

    m_days = _DAYS_AGO_RE.search(combined)
    if m_days:
        candidates.append(ref - timedelta(days=int(m_days.group(1))))

    m_hrs = _HOURS_AGO_RE.search(combined)
    if m_hrs:
        candidates.append(ref - timedelta(hours=int(m_hrs.group(1))))

    m_wks = _WEEKS_AGO_RE.search(combined)
    if m_wks:
        n_w = int(m_wks.group(1)) if m_wks.group(1) else 1
        candidates.append(ref - timedelta(days=7 * n_w))

    m_mos = _MONTHS_AGO_RE.search(combined)
    if m_mos:
        n_m = int(m_mos.group(1)) if m_mos.group(1) else 1
        candidates.append(ref - timedelta(days=30 * n_m))

    m_yr = _LAST_YEAR_RE.search(combined)
    if m_yr:
        n_y = int(m_yr.group(1)) if m_yr.group(1) else 1
        candidates.append(ref - timedelta(days=365 * n_y))

    for m_iso in _ISO_DATE_RE.finditer(combined):
        try:
            dt = datetime(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)), tzinfo=timezone.utc)
            if dt <= ref + timedelta(days=1):
                candidates.append(dt)
        except ValueError:
            pass

    for m_md in _MONTH_DATE_RE.finditer(combined):
        mon = _MONTH_MAP.get(m_md.group(1)[:3].lower())
        day = int(m_md.group(2))
        yr = int(m_md.group(3)) if m_md.group(3) else ref.year
        if mon:
            try:
                dt = datetime(yr, mon, day, tzinfo=timezone.utc)
                if dt > ref + timedelta(days=2) and not m_md.group(3):
                    dt = datetime(yr - 1, mon, day, tzinfo=timezone.utc)
                if dt <= ref + timedelta(days=1):
                    candidates.append(dt)
            except ValueError:
                pass

    for m_hy in _HISTORICAL_YEAR_RE.finditer(combined):
        yr = int(m_hy.group(1))
        if yr < ref.year:
            candidates.append(datetime(yr, 12, 31, tzinfo=timezone.utc))

    return min(candidates) if candidates else None


def compute_incident_fingerprint(
    title: str,
    summary: str = "",
    scope: str = "global",
    affected_symbols: tuple[str, ...] = (),
    severity: str = "SEVERE_HACK",
) -> str:
    """Deterministic fingerprint for deduplicating repeated/syndicated reports of the same incident."""
    combined = f"{title} {summary}".lower()
    if scope == "coin" and affected_symbols:
        return f"coin:{','.join(sorted(affected_symbols))}:{severity.lower()}"
    if scope == "other_exchange":
        m_ex = _OTHER_EXCHANGE_RE.search(combined)
        ex_name = re.sub(r"[^a-z0-9]", "", m_ex.group(1).lower()) if m_ex else "exchange"
        return f"other_exchange:{ex_name}:{severity.lower()}"
    if "binance" in combined:
        return f"global:binance:{severity.lower()}"
    if re.search(r"\b(usdt|tether|usdc|stablecoin)\b", combined):
        return f"global:stablecoin:{severity.lower()}"
    # Fallback: salient alphanumeric words (excluding numbers/filler)
    tokens = [
        w
        for w in re.findall(r"[a-z]{4,}", title.lower())
        if w not in ("update", "report", "says", "after", "following", "again", "still", "more", "with", "from", "that", "this")
    ]
    core = "_".join(sorted(set(tokens))[:4]) or "incident"
    return f"{scope}:{core}:{severity.lower()}"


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
        inc_dt = extract_incident_datetime(title, summary, pub_dt)
        fp = compute_incident_fingerprint(title, summary, scope, affected, sev)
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
                incident_utc=inc_dt,
                fingerprint=fp,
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
    lookback_hours: int = 24,
) -> list[UntrustedNewsItem]:
    cutoff = now_utc - timedelta(hours=lookback_hours)
    out: list[UntrustedNewsItem] = []
    for it in snapshot.items:
        eff_dt = it.incident_utc or extract_incident_datetime(it.title, it.summary, it.published_utc, now_utc)
        if eff_dt is None:
            if it.published_utc is None or it.published_utc >= cutoff:
                out.append(it)
        elif eff_dt >= cutoff:
            out.append(it)
    return out
