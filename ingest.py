from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote_plus
from urllib.request import Request, urlopen


DB_PATH = Path("market_news.db")
FEED_PATH = Path("docs/feed.json")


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
            url TEXT NOT NULL UNIQUE,
            published_at_utc TEXT NOT NULL,
            fetched_at_utc TEXT NOT NULL,
            ticker TEXT,
            company_name TEXT,
            market_cap_usd REAL
        )
        """
    )
    db.commit()
    return db


class MultiCountryFirehoseFetcher:
    """Zero-key firehose for IT, FR, GR, CA, and US disclosures & earnings."""

    def __init__(self, max_items_per_query: int = 25) -> None:
        self.max_items = max_items_per_query
        # (country_code, lang, hl, gl, ceid, query)
        self.feeds: list[tuple[str, str, str, str, str, str]] = [
            # Italy
            ("IT", "it", "it", "IT", "IT:it", "site:emarketstorage.it OR site:1info.it"),
            (
                "IT",
                "it",
                "it",
                "IT",
                "IT:it",
                "(site:teleborsa.it OR site:borsaitaliana.it) (risultati OR trimestre OR bilancio OR utile OR ricavi OR dividendo)",
            ),
            # France
            ("FR", "fr", "fr", "FR", "FR:fr", "site:info-financiere.gouv.fr OR site:actusnews.com"),
            (
                "FR",
                "fr",
                "fr",
                "FR",
                "FR:fr",
                "site:globenewswire.com (Euronext Paris OR Euronext Growth) (résultats OR chiffre d'affaires OR communiqué)",
            ),
            # Greece
            ("GR", "el", "el", "GR", "GR:el", 'site:athexgroup.gr OR "ATHEX" (αποτελέσματα OR ανακοίνωση OR earnings)'),
            (
                "GR",
                "en",
                "en",
                "US",
                "US:en",
                'site:athexgroup.gr OR "Athens Exchange" (results OR announcement OR acquisition)',
            ),
            # Canada
            (
                "CA",
                "en",
                "en",
                "CA",
                "CA:en",
                "site:newsfilecorp.com (results OR earnings OR financial OR announces OR acquisition)",
            ),
            (
                "CA",
                "en",
                "en",
                "CA",
                "CA:en",
                "site:globenewswire.com (TSX OR TSXV OR CSE) (earnings OR results OR financial)",
            ),
            # United States
            (
                "US",
                "en",
                "en",
                "US",
                "US:en",
                '(site:globenewswire.com OR site:businesswire.com OR site:prnewswire.com) ("reports" OR "announces") (results OR earnings OR quarter)',
            ),
        ]

    def fetch_all(self) -> list[dict]:
        items: list[dict] = []
        seen_urls: set[str] = set()

        for country, lang, hl, gl, ceid, q in self.feeds:
            url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl={hl}&gl={gl}&ceid={ceid}"
            req = Request(url, headers={"User-Agent": "Mozilla/5.0 (EU-InfoArb)"})
            try:
                with urlopen(req, timeout=15) as resp:
                    root = ET.fromstring(resp.read())
            except Exception as exc:
                print(f"[warn] {country} feed failed: {exc}")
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
            time.sleep(0.8)

        return items


def store_articles(db: sqlite3.Connection, items: list[dict]) -> int:
    inserted = 0
    for item in items:
        cur = db.execute(
            """
            INSERT OR IGNORE INTO articles (
                id, country, language, source, title, url,
                published_at_utc, fetched_at_utc, ticker, company_name, market_cap_usd
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item["id"],
                item["country"],
                item["language"],
                item["source"],
                item["title"],
                item["url"],
                item["published_at_utc"],
                item["fetched_at_utc"],
                item["ticker"],
                item["company_name"],
                item["market_cap_usd"],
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
        SELECT id, country, language, source, title, url,
               published_at_utc, ticker, company_name, market_cap_usd
        FROM articles
        ORDER BY published_at_utc DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()

    payload = {
        "updated_at_utc": utc_now_iso(),
        "count": len(rows),
        "items": [
            {
                "id": r[0],
                "country": r[1],
                "language": r[2],
                "source": r[3],
                "title": r[4],
                "url": r[5],
                "published_at_utc": r[6],
                "ticker": r[7],
                "company_name": r[8],
                "market_cap_usd": r[9],
            }
            for r in rows
        ],
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    db = init_db(DB_PATH)
    fetcher = MultiCountryFirehoseFetcher()
    fetched = fetcher.fetch_all()
    new_count = store_articles(db, fetched)
    export_feed_json(db, FEED_PATH)
    print(f"Fetched: {len(fetched)} | New inserted: {new_count} | Exported to {FEED_PATH}")
