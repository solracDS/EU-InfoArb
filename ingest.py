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

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, application/rss+xml, application/xml, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

EXCHANGE_SUFFIX = {
    # US / OTC
    "NASDAQ": "",
    "NYSE": "",
    "NYSEAMERICAN": "",
    "AMEX": "",
    "OTCQX": "",
    "OTCQB": "",
    "OTCID": "",
    "OTC": "",
    "PINKSHEETS": "",
    "PINK": "",
    # Canada
    "TSX": ".TO",
    "TSE": ".TO",
    "TSXV": ".V",
    "CVE": ".V",
    "CSE": ".CN",
    # Italy (Borsa Italiana / Milan)
    "BIT": ".MI",
    "MIL": ".MI",
    "XMIL": ".MI",
    "EGM": ".MI",
    # Greece (Athens Stock Exchange / ATHEX)
    "ATH": ".AT",
    "ATHEX": ".AT",
    "XATH": ".AT",
    # Sweden (Nasdaq Stockholm / First North)
    "STO": ".ST",
    "OMX": ".ST",
    "XSTO": ".ST",
    "NGM": ".ST",
    "FNSE": ".ST",
    "FIRST NORTH": ".ST",
    # France (Euronext Paris / Growth)
    "EPA": ".PA",
    "PAR": ".PA",
    "XPAR": ".PA",
}

EXCHANGE_COUNTRY = {
    "BIT": "IT", "MIL": "IT", "XMIL": "IT", "EGM": "IT",
    "ATH": "GR", "ATHEX": "GR", "XATH": "GR",
    "STO": "SE", "OMX": "SE", "XSTO": "SE", "NGM": "SE", "FNSE": "SE", "FIRST NORTH": "SE",
    "EPA": "FR", "PAR": "FR", "XPAR": "FR",
    "TSX": "CA", "TSE": "CA", "TSXV": "CA", "CVE": "CA", "CSE": "CA",
}

FX_TO_USD = {
    "USD": 1.0,
    "EUR": 1.08,
    "CAD": 0.72,
    "GBP": 1.27,
    "SEK": 0.095,
}

EU_KNOWN_TICKERS: dict[str, tuple[str, str]] = {
    # Add high-signal EU micro/small-caps as you spot them in logs
    "LEONARDO": ("LDO.MI", "IT"),
    "FINCANTIERI": ("FCT.MI", "IT"),
    "EVOLUTION": ("EVO.ST", "SE"),
}

EXCH_KEYS = "|".join(sorted((re.escape(k) for k in EXCHANGE_SUFFIX), key=len, reverse=True))
TICKER_RE = re.compile(
    rf"(?:\b({EXCH_KEYS})\s*[:\-]\s*([A-Z0-9.\-]{{1,8}})\b)"
    r"|(?:^([A-Z]{4,5})\s*[-–|]\s+)",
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


def translate_to_english(text: str, lang: str = "auto") -> str:
    if not text or lang == "en":
        return text
    try:
        return GoogleTranslator(source="auto", target="en").translate(text[:4500]) or text
    except Exception as exc:
        print(f"[warn] translation failed: {exc}")
        return text


def fetch_article_body_raw(url: str) -> str | None:
    try:
        downloaded = trafilatura.fetch_url(url)
        if not downloaded:
            return None
        raw_text = trafilatura.extract(downloaded) or ""
        return raw_text[:4500] if raw_text else None
    except Exception:
        return None


def extract_ticker_info(text: str, fallback_country: str = "US") -> tuple[str | None, str | None, str]:
    if not text:
        return None, None, fallback_country
    m = TICKER_RE.search(text.strip())
    if not m:
        return None, None, fallback_country

    exch, sym, lead_otc = m.group(1), m.group(2), m.group(3)
    if lead_otc:
        t = lead_otc.upper()
        return t, t, fallback_country

    exch_u = exch.upper()
    sym_u = sym.upper().replace(".", "-") if "." in sym and exch_u in {"BIT", "STO", "ATH"} else sym.upper()
    suffix = EXCHANGE_SUFFIX.get(exch_u, "")
    yf_symbol = f"{sym_u}{suffix}"
    country = EXCHANGE_COUNTRY.get(exch_u, fallback_country)
    return yf_symbol, yf_symbol, country


def resolve_eu_fallback(title: str, country: str) -> tuple[str | None, str | None]:
    upper = (title or "").upper()
    for needle, (yf_sym, mapped_country) in EU_KNOWN_TICKERS.items():
        if needle in upper and (country in ("IT", "FR", "GR", "SE") or mapped_country == country):
            return yf_sym, yf_sym
    return None, None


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
    time.sleep(0.3)
    return company_name, cap_usd, price_usd, volume, shares_float


def fetch_otc_backend(limit: int = 100) -> list[dict]:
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


def fetch_rss(url: str, source_name: str, country: str = "US", lang: str = "auto", retries: int = 2) -> list[dict]:
    items: list[dict] = []
    root = None
    delay = 3.0
    for attempt in range(retries + 1):
        req = Request(url, headers=HTTP_HEADERS)
        try:
            with urlopen(req, timeout=15) as resp:
                root = ET.fromstring(resp.read())
            break
        except HTTPError as exc:
            if exc.code in (429, 403, 503) and attempt < retries:
                time.sleep(delay)
                delay *= 2
                continue
            print(f"[warn] {source_name} RSS failed: {exc}")
            return items
        except Exception as exc:
            print(f"[warn] {source_name} RSS failed: {exc}")
            return items

    if root is None:
        return items

    for entry in root.findall("./channel/item"):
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

        ticker, _, detected_country = extract_ticker_info(title, country)
        if not ticker:
            ticker, _, detected_country = extract_ticker_info(desc, country)

        items.append(
            {
                "id": hashlib.sha256(link.encode("utf-8")).hexdigest()[:16],
                "country": detected_country,
                "language": lang,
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
    seen_urls: set[str] = set()

    for item in items:
        if item["url"] in seen_urls:
            continue
        seen_urls.add(item["url"])

        if db.execute("SELECT 1 FROM articles WHERE url = ?", (item["url"],)).fetchone():
            continue

        raw_body = fetch_article_body_raw(item["url"])
        country = item["country"]

        ticker = item.get("ticker")
        yf_symbol = ticker
        if not ticker:
            ticker, yf_symbol, country = extract_ticker_info(item["title"], country)
        if not ticker and raw_body:
            ticker, yf_symbol, country = extract_ticker_info(raw_body[:2000], country)
        if not ticker and country in ("IT", "FR", "GR", "SE"):
            ticker, yf_symbol = resolve_eu_fallback(item["title"], country)

        # Keep EU items even without a verified ticker so they aren't silently wiped;
        # keep US/OTC/CA strict if you only want quote-backed rows there.
        if country not in ("IT", "FR", "GR", "SE") and (not ticker or not yf_symbol):
            continue

        company_name = item.get("company_name")
        cap_usd = None
        price_usd = None
        volume = None
        shares_float = None

        if yf_symbol:
            looked_name, cap_usd, price_usd, volume, shares_float = lookup_quote_snapshot(db, yf_symbol)
            company_name = company_name or looked_name

        lang = item["language"]
        title_en = translate_to_english(item["title"], lang)
        body_en = translate_to_english(raw_body, lang) if raw_body else None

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
                country,
                lang,
                item["source"],
                item["title"],
                title_en,
                body_en,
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


def export_feed_json(db: sqlite3.Connection, out_path: Path, limit: int | None = None) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    has_signals = (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='signals'"
        ).fetchone()
        is not None
    )

    if has_signals:
        sql = """
            SELECT a.id, a.country, a.language, a.source, a.title, a.title_en, a.body_en, a.url,
                   a.published_at_utc, a.ticker, a.company_name, a.market_cap_usd,
                   a.price_usd, a.volume, a.shares_float,
                   s.signal_tier, s.catalyst_score, s.catalyst_type, s.ret_1d_pct, s.signal_reasons_json
            FROM articles a
            LEFT JOIN signals s ON s.article_id = a.id
            WHERE (a.ticker IS NOT NULL AND a.ticker != '') OR a.country IN ('IT', 'FR', 'GR', 'SE')
            ORDER BY a.published_at_utc DESC
        """
    else:
        sql = """
            SELECT id, country, language, source, title, title_en, body_en, url,
                   published_at_utc, ticker, company_name, market_cap_usd,
                   price_usd, volume, shares_float
            FROM articles
            WHERE (ticker IS NOT NULL AND ticker != '') OR country IN ('IT', 'FR', 'GR', 'SE')
            ORDER BY published_at_utc DESC
        """

    rows = db.execute(sql + (" LIMIT ?" if limit is not None else ""), (limit,) if limit is not None else ()).fetchall()

    items = []
    for r in rows:
        item = {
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
        if has_signals:
            item["signal_tier"] = r[15] or "NONE"
            item["signal_score"] = r[16] or 0
            item["catalyst_type"] = r[17] or "GENERAL"
            item["ret_1d_pct"] = r[18]
            item["signal_reasons"] = json.loads(r[19] or "[]")
        items.append(item)

    payload = {
        "generated_at_utc": utc_now_iso(),
        "count": len(items),
        "items": items,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    db = init_db(DB_PATH)
    items: list[dict] = []
    source_counts: list[tuple[str, int]] = []

    def collect(name: str, batch: list[dict]) -> None:
        source_counts.append((name, len(batch)))
        items.extend(batch)

    # 1) Direct OTC Markets backend (when reachable)
    collect("OTC_Backend", fetch_otc_backend(limit=100))

    # 2) Direct wire RSS feeds (US / OTC / CA / EU) — zero Google redirect wrappers
    direct_feeds = [
        (
            "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/GlobeNewswire%20-%20News%20about%20Public%20Companies",
            "GlobeNewswire",
            "US",
            "auto",
        ),
        (
            "https://www.globenewswire.com/RssFeed/subjectcode/13-Earnings%20Releases%20and%20Operating%20Results/feedTitle/GlobeNewswire%20-%20Earnings%20Releases%20and%20Operating%20Results",
            "GlobeNewswire (Earnings)",
            "US",
            "auto",
        ),
        (
            "https://www.globenewswire.com/RssFeed/subjectcode/27-Mergers%20and%20Acquisitions/feedTitle/GlobeNewswire%20-%20Mergers%20and%20Acquisitions",
            "GlobeNewswire (M&A)",
            "US",
            "auto",
        ),
        ("https://www.newsfilecorp.com/rss/feed", "Newsfile", "US", "auto"),
        ("https://www.prnewswire.com/rss/news-releases-list.rss", "PR Newswire", "US", "auto"),
        ("https://www.actusnews.com/en/rss", "Actusnews (FR)", "FR", "auto"),
    ]
    for url, name, country, lang in direct_feeds:
        collect(name, fetch_rss(url, name, country=country, lang=lang))
        time.sleep(1.5)

    # 3) Targeted regional feeds (Italy, Greece, Sweden, France) via Google News RSS
    eu_queries = [
        ("IT", "it", "it", "IT", "IT:it", "(BIT: OR MIL: OR EGM:) OR site:emarketstorage.it OR site:1info.it"),
        ("FR", "fr", "fr", "FR", "FR:fr", '(EPA: OR "Euronext Paris" OR "Euronext Growth") OR site:info-financiere.gouv.fr'),
        ("GR", "el", "el", "GR", "GR:el", "(ATHEX: OR ATH:) OR site:athexgroup.gr"),
        ("SE", "sv", "sv", "SE", "SE:sv", '(STO: OR "First North" OR NGM:) OR site:mfn.se'),
    ]
    for country, lang, hl, gl, ceid, q in eu_queries:
        rss_url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl={hl}&gl={gl}&ceid={ceid}"
        collect(f"{country}_RSS", fetch_rss(rss_url, f"{country} Wire", country=country, lang=lang))
        time.sleep(2.5)

    new_count = store_and_enrich(db, items)
    export_feed_json(db, FEED_PATH, limit=None)

    by_country = db.execute(
        "SELECT country, COUNT(*) FROM articles GROUP BY country ORDER BY COUNT(*) DESC"
    ).fetchall()
    total_db = db.execute("SELECT COUNT(*) FROM articles").fetchone()[0]

    print("Source counts:", source_counts)
    print("DB counts by country:", by_country)
    print(f"Fetched: {len(items)} | New inserted: {new_count} | Total archive: {total_db} | Exported to {FEED_PATH}")
