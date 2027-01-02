from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote_plus
from urllib.request import Request, urlopen

import trafilatura
import yfinance as yf

DB_PATH = Path("market_news.db")
FEED_PATH = Path("docs/feed.json")

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, application/rss+xml, application/xml, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

# Match OTC/US ticker patterns like (OTCQB: ABCD), (OTCQX: WXYZ), OTC: EFGH, (PINKSHEETS: IJKL)
OTC_TICKER_RE = re.compile(
    r"\b(?:OTCQX|OTCQB|OTCID|OTC|PINKSHEETS|PINK)\s*[:\-]\s*([A-Z]{4,5})\b",
    re.I,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def init_db(db_path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(db_path)
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS articles (
            id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            language TEXT NOT NULL,
            source TEXT NOT NULL,
            title TEXT NOT NULL,
            title_en TEXT,
            body_en TEXT,
            url TEXT NOT NULL UNIQUE,
            published_at_utc TEXT NOT NULL,
            fetched_at_utc TEXT NOT NULL,
            ticker TEXT,
            company_name TEXT,
            market_cap_usd REAL,
            price_usd REAL,
            volume REAL,
            shares_float REAL
        )
        """
    )

    cols = {row[1] for row in db.execute("PRAGMA table_info(articles)").fetchall()}
    if cols and "url" not in cols:
        db.execute("DROP TABLE articles")
        db.commit()
        return init_db(db_path)

    for col, col_type in [
        ("title_en", "TEXT"),
        ("body_en", "TEXT"),
        ("price_usd", "REAL"),
        ("volume", "REAL"),
        ("shares_float", "REAL"),
    ]:
        if col not in cols:
            db.execute(f"ALTER TABLE articles ADD COLUMN {col} {col_type}")

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS market_caps (
            yf_symbol TEXT PRIMARY KEY,
            company_name TEXT,
            market_cap_usd REAL,
            price_usd REAL,
            volume REAL,
            shares_float REAL,
            updated_at_utc TEXT NOT NULL
        )
        """
    )
    mcols = {row[1] for row in db.execute("PRAGMA table_info(market_caps)").fetchall()}
    for col, col_type in [
        ("price_usd", "REAL"),
        ("volume", "REAL"),
        ("shares_float", "REAL"),
    ]:
        if col not in mcols:
            db.execute(f"ALTER TABLE market_caps ADD COLUMN {col} {col_type}")

    db.commit()
    return db


def fetch_article_body(url: str) -> str | None:
    try:
        downloaded = trafilatura.fetch_url(url)
        if not downloaded:
            return None
        text = trafilatura.extract(downloaded) or ""
        return text[:4500] if text else None
    except Exception:
        return None


def extract_otc_ticker(text: str) -> str | None:
    if not text:
        return None
    m = OTC_TICKER_RE.search(text)
    return m.group(1).upper() if m else None


def lookup_quote_snapshot(
    db: sqlite3.Connection, yf_symbol: str
) -> tuple[str | None, float | None, float | None, float | None, float | None]:
    row = db.execute(
        """
        SELECT company_name, market_cap_usd, price_usd, volume, shares_float, updated_at_utc
        FROM market_caps WHERE yf_symbol = ?
        """,
        (yf_symbol,),
    ).fetchone()

    if row:
        try:
            updated = datetime.fromisoformat(row[5])
            if datetime.now(timezone.utc) - updated < timedelta(days=7):
                return row[0], row[1], row[2], row[3], row[4]
        except Exception:
            pass

    company_name = None
    cap_usd = None
    price_usd = None
    volume = None
    shares_float = None

    try:
        info = yf.Ticker(yf_symbol).info or {}
        company_name = info.get("shortName") or info.get("longName")

        raw_cap = info.get("marketCap")
        if raw_cap:
            cap_usd = float(raw_cap)

        raw_price = info.get("currentPrice") or info.get("regularMarketPrice") or info.get("previousClose")
        if raw_price is not None:
            price_usd = float(raw_price)

        raw_vol = info.get("volume") or info.get("regularMarketVolume")
        if raw_vol is not None:
            volume = float(raw_vol)

        raw_shares = info.get("floatShares") or info.get("sharesOutstanding")
        if raw_shares is not None:
            shares_float = float(raw_shares)
    except Exception as exc:
        print(f"[warn] yfinance lookup failed for {yf_symbol}: {exc}")

    db.execute(
        """
        INSERT INTO market_caps (
            yf_symbol, company_name, market_cap_usd, price_usd, volume, shares_float, updated_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(yf_symbol) DO UPDATE SET
            company_name = COALESCE(excluded.company_name, market_caps.company_name),
            market_cap_usd = COALESCE(excluded.market_cap_usd, market_caps.market_cap_usd),
            price_usd = COALESCE(excluded.price_usd, market_caps.price_usd),
            volume = COALESCE(excluded.volume, market_caps.volume),
            shares_float = COALESCE(excluded.shares_float, market_caps.shares_float),
            updated_at_utc = excluded.updated_at_utc
        """,
        (yf_symbol, company_name, cap_usd, price_usd, volume, shares_float, utc_now_iso()),
    )
    db.commit()
    time.sleep(0.35)
    return company_name, cap_usd, price_usd, volume, shares_float


def fetch_otc_backend(limit: int = 40) -> list[dict]:
    """Primary: direct OTC Markets backend JSON."""
    url = f"https://backend.otcmarkets.com/otcapi/company/dns/news?page=1&pageSize={limit}"
    req = Request(url, headers={**HTTP_HEADERS, "Referer": "https://www.otcmarkets.com/"})
    items: list[dict] = []
    try:
        with urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        records = data.get("records") if isinstance(data, dict) else []
        for rec in records or []:
            sym = (rec.get("symbol") or "").strip().upper()
            title = (rec.get("title") or rec.get("headline") or "").strip()
            link = (rec.get("url") or "").strip()
            if link and link.startswith("/"):
                link = f"https://www.otcmarkets.com{link}"
            if not title or not link:
                continue

            pub_raw = rec.get("releaseDate")
            try:
                published_at = (
                    datetime.fromisoformat(str(pub_raw).replace("Z", "+00:00"))
                    .astimezone(timezone.utc)
                    .replace(microsecond=0)
                    .isoformat()
                    if pub_raw
                    else utc_now_iso()
                )
            except Exception:
                published_at = utc_now_iso()

            items.append(
                {
                    "id": hashlib.sha256(link.encode("utf-8")).hexdigest()[:16],
                    "country": "US",
                    "language": "en",
                    "source": "OTC Markets",
                    "title": title,
                    "url": link,
                    "published_at_utc": published_at,
                    "fetched_at_utc": utc_now_iso(),
                    "ticker": sym or None,
                    "company_name": rec.get("companyName") or None,
                }
            )
    except Exception as exc:
        print(f"[warn] OTC Markets backend fetch failed: {exc}")
    return items


def fetch_rss(url: str, source_name: str, limit: int = 30) -> list[dict]:
    items: list[dict] = []
    req = Request(url, headers=HTTP_HEADERS)
    try:
        with urlopen(req, timeout=15) as resp:
            root = ET.fromstring(resp.read())
    except HTTPError as exc:
        print(f"[warn] {source_name} RSS failed: {exc}")
        return items
    except Exception as exc:
        print(f"[warn] {source_name} RSS failed: {exc}")
        return items

    for entry in root.findall("./channel/item")[:limit]:
        title = (entry.findtext("title") or "").strip()
        link = (entry.findtext("link") or "").strip()
        pub_raw = (entry.findtext("pubDate") or "").strip()
        desc = (entry.findtext("description") or "").strip()
        if not title or not link:
            continue

        try:
            pub_utc = parsedate_to_datetime(pub_raw).astimezone(timezone.utc)
            published_at = pub_utc.replace(microsecond=0).isoformat()
        except Exception:
            published_at = utc_now_iso()

        ticker = extract_otc_ticker(title) or extract_otc_ticker(desc)
        items.append(
            {
                "id": hashlib.sha256(link.encode("utf-8")).hexdigest()[:16],
                "country": "US",
                "language": "en",
                "source": source_name,
                "title": title,
                "url": link,
                "published_at_utc": published_at,
                "fetched_at_utc": utc_now_iso(),
                "ticker": ticker,
                "company_name": None,
            }
        )
    return items


def store_and_enrich(db: sqlite3.Connection, items: list[dict]) -> int:
    inserted = 0
    for item in items:
        if db.execute("SELECT 1 FROM articles WHERE url = ?", (item["url"],)).fetchone():
            continue

        body = fetch_article_body(item["url"])
        ticker = item.get("ticker") or extract_otc_ticker(item["title"]) or extract_otc_ticker(body or "")

        # Strictly require a ticker so every row in the terminal has quote potential
        if not ticker:
            continue

        company_name, cap_usd, price_usd, volume, shares_float = lookup_quote_snapshot(db, ticker)
        company_name = item.get("company_name") or company_name

        cur = db.execute(
            """
            INSERT OR IGNORE INTO articles (
                id, country, language, source, title, title_en, body_en, url,
                published_at_utc, fetched_at_utc, ticker, company_name,
                market_cap_usd, price_usd, volume, shares_float
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item["id"],
                item["country"],
                item["language"],
                item["source"],
                item["title"],
                item["title"],
                body,
                item["url"],
                item["published_at_utc"],
                item["fetched_at_utc"],
                ticker,
                company_name,
                cap_usd,
                price_usd,
                volume,
                shares_float,
            ),
        )
        if cur.rowcount > 0:
            inserted += 1
    db.commit()
    return inserted


def export_feed_json(db: sqlite3.Connection, out_path: Path, limit: int = 300) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rows = db.execute(
        """
        SELECT id, country, language, source, title, title_en, body_en, url,
               published_at_utc, ticker, company_name, market_cap_usd,
               price_usd, volume, shares_float
        FROM articles
        WHERE ticker IS NOT NULL AND ticker != ''
        ORDER BY published_at_utc DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()

    payload = {
        "generated_at_utc": utc_now_iso(),
        "count": len(rows),
        "items": [
            {
                "id": r[0],
                "country": r[1],
                "language": r[2],
                "source": r[3],
                "title": r[4],
                "title_en": r[5],
                "body_en": r[6],
                "url": r[7],
                "published_at_utc": r[8],
                "ticker": r[9],
                "company_name": r[10],
                "market_cap_usd": r[11],
                "price_usd": r[12],
                "volume": r[13],
                "shares_float": r[14],
            }
            for r in rows
        ],
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    db = init_db(DB_PATH)
    items = fetch_otc_backend(limit=40)

    # Backup: direct OTC-tagged wire RSS feeds (no Google redirect URLs)
    if not items:
        gn_url = (
            "https://www.globenewswire.com/RssFeed/orgclass/1/"
            "feedTitle/GlobeNewswire%20-%20News%20about%20Public%20Companies"
        )
        items.extend(fetch_rss(gn_url, "GlobeNewswire", limit=40))
        nf_url = "https://www.newsfilecorp.com/rss/feed"
        items.extend(fetch_rss(nf_url, "Newsfile", limit=40))

    new_count = store_and_enrich(db, items)
    export_feed_json(db, FEED_PATH)
    print(f"Fetched: {len(items)} | New ticker-verified OTC inserted: {new_count} | Exported to {FEED_PATH}")
