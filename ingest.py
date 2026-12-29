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
from deep_translator import GoogleTranslator

DB_PATH = Path("market_news.db")
FEED_PATH = Path("docs/feed.json")

EXCHANGE_SUFFIX = {
    "BIT": ".MI",
    "MIL": ".MI",
    "XMIL": ".MI",
    "EPA": ".PA",
    "PAR": ".PA",
    "XPAR": ".PA",
    "ATH": ".AT",
    "ATHEX": ".AT",
    "TSX": ".TO",
    "TSE": ".TO",
    "TSXV": ".V",
    "CVE": ".V",
    "CSE": ".CN",
    "NASDAQ": "",
    "NYSE": "",
    "NYSEAMERICAN": "",
    "AMEX": "",
    "OTC": "",
    "OTCQX": "",
    "OTCQB": "",
    "OT Pink": "",
}

TICKER_RE = re.compile(
    r"(?:\b(BIT|MIL|XMIL|EPA|PAR|XPAR|ATH|ATHEX|TSXV|TSX|TSE|CVE|CSE|NASDAQ|NYSE|AMEX|NYSEAMERICAN|OTCQX|OTCQB|OTC)\s*[:\-]\s*([A-Z0-9.\-]{1,8})\b)"
    r"|(?:\$([A-Z]{1,5})\b)"
)

FX_TO_USD = {"USD": 1.0, "EUR": 1.08, "CAD": 0.72, "GBP": 1.27}

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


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


def translate_to_english(text: str, lang: str) -> str:
    if not text or lang == "en":
        return text
    try:
        return GoogleTranslator(source="auto", target="en").translate(text[:4500]) or text
    except Exception as exc:
        print(f"[warn] translation failed: {exc}")
        return text


def fetch_article_body_en(url: str, lang: str) -> str | None:
    try:
        downloaded = trafilatura.fetch_url(url)
        if not downloaded:
            return None
        raw_text = trafilatura.extract(downloaded) or ""
        if not raw_text:
            return None
        return translate_to_english(raw_text[:4500], lang)
    except Exception:
        return None


def extract_yf_symbol(text: str, country: str) -> tuple[str | None, str | None]:
    if not text:
        return None, None
    m = TICKER_RE.search(text.upper())
    if not m:
        return None, None

    exch, sym, dollar_sym = m.group(1), m.group(2), m.group(3)
    if dollar_sym:
        return (dollar_sym, dollar_sym) if country == "US" else (None, None)

    suffix = EXCHANGE_SUFFIX.get(exch.upper(), "")
    return sym, f"{sym}{suffix}"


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
        ticker_obj = yf.Ticker(yf_symbol)
        info = ticker_obj.info or {}
        currency = (info.get("currency") or "USD").upper()
        rate = FX_TO_USD.get(currency, 1.0)
        company_name = info.get("shortName") or info.get("longName")

        raw_cap = info.get("marketCap")
        if raw_cap:
            cap_usd = float(raw_cap) * rate

        raw_price = info.get("currentPrice") or info.get("regularMarketPrice") or info.get("previousClose")
        if raw_price is not None:
            price_usd = float(raw_price) * rate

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


def fetch_google_rss_with_retry(url: str, label: str, max_retries: int = 2) -> ET.Element | None:
    delay = 4.0
    for attempt in range(max_retries + 1):
        req = Request(url, headers=HTTP_HEADERS)
        try:
            with urlopen(req, timeout=15) as resp:
                return ET.fromstring(resp.read())
        except HTTPError as exc:
            if exc.code == 429 and attempt < max_retries:
                print(f"[warn] {label} rate-limited (429), retrying in {delay:.0f}s...")
                time.sleep(delay)
                delay *= 2
                continue
            print(f"[warn] {label} feed failed: {exc}")
            return None
        except Exception as exc:
            print(f"[warn] {label} feed failed: {exc}")
            return None
    return None


def fetch_otc_news(limit: int = 30) -> list[dict]:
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
                    "market_cap_usd": None,
                }
            )
        return items
    except Exception as exc:
        print(f"[warn] OTC Markets backend fetch failed: {exc}")

    # Zero-cost fallback when runner IP gets 403
    q = 'site:otcmarkets.com/stock/ (news OR release OR filing OR reports)'
    rss_url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=en&gl=US&ceid=US:en"
    root = fetch_google_rss_with_retry(rss_url, "OTC-Fallback")
    if root is None:
        return items

    for entry in root.findall("./channel/item")[:limit]:
        title = (entry.findtext("title") or "").strip()
        link = (entry.findtext("link") or "").strip()
        pub_raw = (entry.findtext("pubDate") or "").strip()
        if not title or not link:
            continue

        m = re.search(r"otcmarkets\.com/stock/([A-Z0-9.\-]{1,8})", link, re.I)
        sym = m.group(1).upper() if m else None

        try:
            pub_utc = parsedate_to_datetime(pub_raw).astimezone(timezone.utc)
            published_at = pub_utc.replace(microsecond=0).isoformat()
        except Exception:
            published_at = utc_now_iso()

        items.append(
            {
                "id": hashlib.sha256(link.encode("utf-8")).hexdigest()[:16],
                "country": "US",
                "language": "en",
                "source": "OTC Markets (RSS)",
                "title": title,
                "url": link,
                "published_at_utc": published_at,
                "fetched_at_utc": utc_now_iso(),
                "ticker": sym,
                "company_name": None,
                "market_cap_usd": None,
            }
        )
    return items


class MultiCountryFirehoseFetcher:
    def __init__(self, max_items_per_query: int = 20) -> None:
        self.max_items = max_items_per_query
        self.feeds: list[tuple[str, str, str, str, str, str]] = [
            ("IT", "it", "it", "IT", "IT:it", "site:emarketstorage.it OR site:1info.it"),
            ("IT", "it", "it", "IT", "IT:it", "(site:teleborsa.it OR site:borsaitaliana.it) (risultati OR trimestre OR bilancio OR utile OR ricavi)"),
            ("FR", "fr", "fr", "FR", "FR:fr", "site:info-financiere.gouv.fr OR site:actusnews.com"),
            ("FR", "fr", "fr", "FR", "FR:fr", "site:globenewswire.com (Euronext Paris OR Euronext Growth) (résultats OR communiqué)"),
            ("GR", "el", "el", "GR", "GR:el", 'site:athexgroup.gr OR "ATHEX" (αποτελέσματα OR ανακοίνωση)'),
            ("GR", "en", "en", "US", "US:en", 'site:athexgroup.gr OR "Athens Exchange" (results OR announcement)'),
            ("CA", "en", "en", "CA", "CA:en", "site:newsfilecorp.com (results OR earnings OR announces OR acquisition)"),
            ("CA", "en", "en", "CA", "CA:en", "site:globenewswire.com (TSX OR TSXV OR CSE) (earnings OR results)"),
            ("US", "en", "en", "US", "US:en", '(site:globenewswire.com OR site:businesswire.com) ("NASDAQ:" OR "NYSE:" OR "OTCQB:" OR "OTCQX:") (results OR offering OR acquisition)'),
        ]

    def fetch_all(self) -> list[dict]:
        items: list[dict] = []
        seen_urls: set[str] = set()

        for country, lang, hl, gl, ceid, q in self.feeds:
            url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl={hl}&gl={gl}&ceid={ceid}"
            root = fetch_google_rss_with_retry(url, country)
            if root is None:
                time.sleep(5.0)
                continue

            for entry in root.findall("./channel/item")[: self.max_items]:
                title = (entry.findtext("title") or "").strip()
                link = (entry.findtext("link") or "").strip()
                pub_raw = (entry.findtext("pubDate") or "").strip()
                source = (entry.findtext("source") or f"{country} Wire").strip()

                if not title or not link or link in seen_urls:
                    continue
                seen_urls.add(link)

                try:
                    pub_utc = parsedate_to_datetime(pub_raw).astimezone(timezone.utc)
                    published_at = pub_utc.replace(microsecond=0).isoformat()
                except Exception:
                    published_at = utc_now_iso()

                items.append(
                    {
                        "id": hashlib.sha256(link.encode("utf-8")).hexdigest()[:16],
                        "country": country,
                        "language": lang,
                        "source": source,
                        "title": title,
                        "url": link,
                        "published_at_utc": published_at,
                        "fetched_at_utc": utc_now_iso(),
                        "ticker": None,
                        "company_name": None,
                        "market_cap_usd": None,
                    }
                )
            time.sleep(4.5)

        return items


def store_and_enrich(db: sqlite3.Connection, items: list[dict]) -> int:
    inserted = 0
    for item in items:
        if db.execute("SELECT 1 FROM articles WHERE url = ?", (item["url"],)).fetchone():
            continue

        title_en = translate_to_english(item["title"], item["language"])
        body_en = fetch_article_body_en(item["url"], item["language"])

        if item.get("ticker"):
            disp_ticker = item["ticker"]
            yf_symbol = item["ticker"]
        else:
            disp_ticker, yf_symbol = extract_yf_symbol(item["title"], item["country"])
            if not yf_symbol and body_en:
                disp_ticker, yf_symbol = extract_yf_symbol(body_en[:1500], item["country"])

        company_name = item.get("company_name")
        cap_usd = item.get("market_cap_usd")
        price_usd = None
        volume = None
        shares_float = None

        if yf_symbol:
            looked_up_name, looked_up_cap, price_usd, volume, shares_float = lookup_quote_snapshot(db, yf_symbol)
            company_name = company_name or looked_up_name
            cap_usd = looked_up_cap if looked_up_cap is not None else cap_usd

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
                title_en,
                body_en,
                item["url"],
                item["published_at_utc"],
                item["fetched_at_utc"],
                disp_ticker,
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
    otc_items = fetch_otc_news(limit=30)
    fetcher = MultiCountryFirehoseFetcher()
    rss_items = fetcher.fetch_all()
    all_fetched = otc_items + rss_items
    new_count = store_and_enrich(db, all_fetched)
    export_feed_json(db, FEED_PATH)
    print(f"Fetched: {len(all_fetched)} (OTC: {len(otc_items)}, RSS: {len(rss_items)}) | New inserted: {new_count} | Exported to {FEED_PATH}")
