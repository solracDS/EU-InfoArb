from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen

import yfinance as yf

CATALYST_PATTERNS: list[tuple[str, int, re.Pattern[str]]] = [
    (
        "EARNINGS_JUMP",
        38,
        re.compile(
            r"\b(?:record\s+(?:revenue|earnings|sales|ebitda)|surge[ds]?|soar[ed]?|jump[ed]?|"
            r"increas\w+\s+\d{2,3}%|up\s+\d{2,3}%|profit\s+(?:rose|grew|jumped)|beats?\s+estimates)\b",
            re.I,
        ),
    ),
    (
        "GUIDANCE_RAISE",
        32,
        re.compile(
            r"\b(?:raises?\s+(?:guidance|outlook|forecast)|upward\s+revision|backlog\s+(?:record|grew|rose))\b",
            re.I,
        ),
    ),
    (
        "CONTRACT_MILESTONE",
        30,
        re.compile(
            r"\b(?:contract\s+award|multi-?year\s+agreement|fda\s+(?:approval|clearance)|"
            r"phase\s+(?:2|3|ii|iii)\s+(?:positive|met\s+primary)|commercial\s+launch|order\s+of)\b",
            re.I,
        ),
    ),
    (
        "MGMT_CHANGE",
        18,
        re.compile(
            r"\b(?:appoints?\s+(?:new\s+)?(?:ceo|cfo|president|chief\s+executive|chairman)|"
            r"management\s+change|board\s+appointment|successor)\b",
            re.I,
        ),
    ),
    (
        "FINANCING_DILUTION",
        -25,
        re.compile(
            r"\b(?:private\s+placement|registered\s+direct|shelf\s+offering|warrant\s+exercise|"
            r"at-the-market|dilution|reverse\s+(?:stock\s+)?split)\b",
            re.I,
        ),
    ),
    (
        "DISTRESSED_DELIST",
        -35,
        re.compile(
            r"\b(?:delisting|going\s+concern|chapter\s+11|bankruptcy|default\s+notice|non-?compliance)\b",
            re.I,
        ),
    ),
]

RISK_OVERRIDE_RE = re.compile(
    r"\b(?:reverse\s+(?:stock\s+)?split|delisting|chapter\s+11|bankruptcy|going\s+concern)\b",
    re.I,
)

MONEY_RE = re.compile(
    r"(?:\$|USD\s*|EUR\s*|€|SEK\s*)(\d+(?:\.\d+)?)\s*(billion|bn|b|million|mm|m|thousand|k)\b",
    re.I,
)

MULT = {
    "b": 1e9, "bn": 1e9, "billion": 1e9,
    "m": 1e6, "mm": 1e6, "million": 1e6,
    "k": 1e3, "thousand": 1e3,
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def init_signal_tables(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS signals (
            article_id TEXT PRIMARY KEY,
            ticker TEXT NOT NULL,
            catalyst_type TEXT NOT NULL,
            catalyst_score INTEGER NOT NULL,
            deal_to_mcap_ratio REAL,
            price_at_ingest REAL,
            ret_1d_pct REAL,
            ret_5d_pct REAL,
            rvol REAL,
            data_quality TEXT NOT NULL,
            signal_tier TEXT NOT NULL,
            signal_reasons_json TEXT NOT NULL,
            computed_at_utc TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS signal_alerts (
            article_id TEXT PRIMARY KEY,
            channel TEXT NOT NULL,
            sent_at_utc TEXT NOT NULL
        )
        """
    )
    db.commit()


def extract_max_deal_usd(text: str) -> float | None:
    best: float | None = None
    for m in MONEY_RE.finditer(text or ""):
        val = float(m.group(1)) * MULT[m.group(2).lower()]
        if best is None or val > best:
            best = val
    return best


def fetch_drift_metrics(ticker: str, price_at_ingest: float | None) -> tuple[float | None, float | None, float | None, str]:
    try:
        hist = yf.Ticker(ticker).history(period="10d", interval="1d")
        if hist is None or hist.empty or "Close" not in hist:
            return None, None, None, "NO_HISTORY"

        closes = [float(x) for x in hist["Close"].dropna().tolist()]
        vols = [float(x) for x in hist["Volume"].dropna().tolist()] if "Volume" in hist else []

        last_close = closes[-1] if closes else None
        base = price_at_ingest if (price_at_ingest and price_at_ingest > 0) else last_close

        ret_1d = None
        if base and len(closes) >= 2 and closes[-2] > 0:
            ret_1d = ((base - closes[-2]) / closes[-2]) * 100.0

        ret_5d = None
        if base and len(closes) >= 6 and closes[-6] > 0:
            ret_5d = ((base - closes[-6]) / closes[-6]) * 100.0

        rvol = None
        if len(vols) >= 4:
            avg_vol = sum(vols[:-1]) / len(vols[:-1])
            if avg_vol > 0:
                rvol = vols[-1] / avg_vol

        quality = "OK" if (rvol is not None and rvol > 0) else "LOW_LIQUIDITY_OR_STALE"
        return ret_1d, ret_5d, rvol, quality
    except Exception:
        return None, None, None, "LOOKUP_ERROR"


def score_article(row: tuple, drift_cache: dict[str, tuple]) -> dict:
    article_id, title_en, title, body_en, ticker, mcap, price_usd = row
    text = f"{title_en or title or ''}\n{(body_en or '')[:2200]}"
    reasons: list[str] = []

    best_type = "GENERAL"
    best_weight = 0
    score = 0

    for c_type, weight, pattern in CATALYST_PATTERNS:
        if pattern.search(text):
            score += weight
            reasons.append(f"{c_type} ({weight:+d})")
            if abs(weight) > abs(best_weight):
                best_type = c_type
                best_weight = weight

    # Percentage jump bonus (e.g., +80% revenue or 3x growth)
    pct_matches = [float(x) for x in re.findall(r"\b(\d{2,4})\s*%", text)]
    if pct_matches and max(pct_matches) >= 50 and best_weight >= 0:
        score += 12
        reasons.append(f"magnitude:{int(max(pct_matches))}%")

    # Deal size vs. market cap
    deal_usd = extract_max_deal_usd(text)
    ratio = None
    if deal_usd and mcap and mcap > 0:
        ratio = deal_usd / mcap
        if ratio >= 0.25 and best_weight >= 0:
            score += 18
            reasons.append(f"deal/mcap:{ratio:.2f}x")

    # Micro/nano cap boost when positive catalyst exists
    if mcap and mcap < 300e6 and score > 0:
        score += 10
        reasons.append("microcap_boost(+10)")

    # Drift / "not priced yet" proxy
    if ticker not in drift_cache:
        drift_cache[ticker] = fetch_drift_metrics(ticker, price_usd)
        time.sleep(0.2)
    ret_1d, ret_5d, rvol, quality = drift_cache[ticker]

    if score > 0 and ret_1d is not None:
        if abs(ret_1d) < 4.0:
            score += 16
            reasons.append(f"flat_1d({ret_1d:+.1f}%)")
        elif ret_1d < -3.0:
            score += 20
            reasons.append(f"lag_dip_1d({ret_1d:+.1f}%)")
        elif ret_1d > 25.0:
            score -= 10
            reasons.append(f"already_spiked({ret_1d:+.1f}%)")

    if score > 0 and rvol is not None and rvol < 0.8:
        score += 8
        reasons.append(f"low_rvol({rvol:.2f}x)")

    score = max(0, min(100, score))

    if RISK_OVERRIDE_RE.search(text) and best_type in ("DISTRESSED_DELIST", "FINANCING_DILUTION"):
        tier = "NONE"
    elif score >= 65:
        tier = "HIGH"
    elif score >= 40:
        tier = "WATCH"
    else:
        tier = "NONE"

    return {
        "article_id": article_id,
        "ticker": ticker,
        "catalyst_type": best_type,
        "catalyst_score": score,
        "deal_to_mcap_ratio": ratio,
        "price_at_ingest": price_usd,
        "ret_1d_pct": ret_1d,
        "ret_5d_pct": ret_5d,
        "rvol": rvol,
        "data_quality": quality,
        "signal_tier": tier,
        "signal_reasons_json": json.dumps(reasons),
        "computed_at_utc": utc_now_iso(),
    }


def _post_json(url: str, payload: dict) -> None:
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "EU-InfoArb-Signals"},
        method="POST",
    )
    with urlopen(req, timeout=12) as resp:
        resp.read()


def send_alerts(db: sqlite3.Connection, max_per_run: int = 8) -> int:
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    discord_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    slack_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()

    if not ((tg_token and tg_chat) or discord_url or slack_url):
        return 0

    rows = db.execute(
        """
        SELECT a.id, a.ticker, a.company_name, a.country, a.title_en, a.title, a.url,
               a.market_cap_usd, s.catalyst_type, s.catalyst_score, s.ret_1d_pct, s.signal_reasons_json
        FROM signals s
        JOIN articles a ON a.id = s.article_id
        LEFT JOIN signal_alerts al ON al.article_id = s.article_id
        WHERE s.signal_tier = 'HIGH' AND al.article_id IS NULL
        ORDER BY s.catalyst_score DESC, a.published_at_utc DESC
        LIMIT ?
        """,
        (max_per_run,),
    ).fetchall()

    sent = 0
    for r in rows:
        art_id, ticker, comp, country, t_en, title, url, mcap, c_type, score, ret_1d, reasons_j = r
        headline = t_en or title or "Untitled"
        mcap_str = f"${mcap / 1e6:.1f}M" if mcap else "N/A"
        d1_str = f"{ret_1d:+.1f}%" if ret_1d is not None else "N/A"
        reasons = ", ".join(json.loads(reasons_j or "[]"))

        text = (
            f"[HIGH SIGNAL · {score}] {ticker} ({country}) — {c_type}\n"
            f"{headline}\n"
            f"MC: {mcap_str} | 1D: {d1_str} | {reasons}\n"
            f"{url}"
        )

        try:
            if tg_token and tg_chat:
                _post_json(
                    f"https://api.telegram.org/bot{tg_token}/sendMessage",
                    {"chat_id": tg_chat, "text": text, "disable_web_page_preview": True},
                )
            if discord_url:
                _post_json(discord_url, {"content": text})
            if slack_url:
                _post_json(slack_url, {"text": text})

            db.execute(
                "INSERT OR IGNORE INTO signal_alerts (article_id, channel, sent_at_utc) VALUES (?, ?, ?)",
                (art_id, "webhook", utc_now_iso()),
            )
            sent += 1
        except Exception as exc:
            print(f"[warn] alert send failed for {ticker}: {exc}")

    db.commit()
    return sent


def run_signals(db: sqlite3.Connection, batch_limit: int = 120) -> int:
    init_signal_tables(db)
    rows = db.execute(
        """
        SELECT a.id, a.title_en, a.title, a.body_en, a.ticker, a.market_cap_usd, a.price_usd
        FROM articles a
        LEFT JOIN signals s ON s.article_id = a.id
        WHERE a.ticker IS NOT NULL AND a.ticker != '' AND s.article_id IS NULL
        ORDER BY a.published_at_utc DESC
        LIMIT ?
        """,
        (batch_limit,),
    ).fetchall()

    drift_cache: dict[str, tuple] = {}
    scored = 0
    for row in rows:
        sig = score_article(row, drift_cache)
        db.execute(
            """
            INSERT OR REPLACE INTO signals (
                article_id, ticker, catalyst_type, catalyst_score, deal_to_mcap_ratio,
                price_at_ingest, ret_1d_pct, ret_5d_pct, rvol, data_quality,
                signal_tier, signal_reasons_json, computed_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sig["article_id"],
                sig["ticker"],
                sig["catalyst_type"],
                sig["catalyst_score"],
                sig["deal_to_mcap_ratio"],
                sig["price_at_ingest"],
                sig["ret_1d_pct"],
                sig["ret_5d_pct"],
                sig["rvol"],
                sig["data_quality"],
                sig["signal_tier"],
                sig["signal_reasons_json"],
                sig["computed_at_utc"],
            ),
        )
        scored += 1

    db.commit()
    alerted = send_alerts(db)
    print(f"Signals scored: {scored} | Alerts sent: {alerted}")
    return scored
