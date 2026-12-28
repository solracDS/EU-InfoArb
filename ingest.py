from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


@dataclass(frozen=True)
class Company:
    isin: str
    ticker: str
    exchange: str
    country: str
    name: str
    currency: str
    market_cap_local: float | None
    market_cap_usd: float | None


@dataclass(frozen=True)
class NewsItem:
    url: str
    source: str
    language: str
    title: str
    summary: str | None
    published_at_utc: str  # ISO-8601 UTC string


class NewsFetcher(Protocol):
    def fetch_for_company(self, company: Company) -> Iterable[NewsItem]:
        ...


class DummyNewsFetcher:
    """Replace with an RSS/Atom or financial API client."""

    def fetch_for_company(self, company: Company) -> Iterable[NewsItem]:
        return []


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def canonicalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    tracking_prefixes = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid")
    kept_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(tracking_prefixes)
    ]
    clean_path = re.sub(r"/+$", "", parts.path.lower()) or "/"
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), clean_path, urlencode(kept_query), "")
    )


def compute_content_hash(title: str, source: str, published_at_utc: str) -> str:
    norm_title = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    day = published_at_utc[:10]
    payload = f"{norm_title}|{source.strip().lower()}|{day}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def init_db(db_path: Path, schema_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.executescript(schema_path.read_text(encoding="utf-8"))
    return conn


def upsert_companies(conn: sqlite3.Connection, companies: Iterable[Company]) -> None:
    now = utc_now_iso()
    rows = [
        (
            c.isin,
            c.ticker,
            c.exchange,
            c.country,
            c.name,
            c.currency,
            c.market_cap_local,
            c.market_cap_usd,
            now,
        )
        for c in companies
    ]
    with conn:
        conn.executemany(
            """
            INSERT INTO companies (
                isin, ticker, exchange, country, name, currency,
                market_cap_local, market_cap_usd, updated_at_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(isin) DO UPDATE SET
                ticker = excluded.ticker,
                exchange = excluded.exchange,
                country = excluded.country,
                name = excluded.name,
                currency = excluded.currency,
                market_cap_local = excluded.market_cap_local,
                market_cap_usd = excluded.market_cap_usd,
                updated_at_utc = excluded.updated_at_utc
            """,
            rows,
        )


def select_universe(
    conn: sqlite3.Connection,
    *,
    country: str | None = None,
    exchange: str | None = None,
    min_cap_usd: float | None = None,
    max_cap_usd: float | None = None,
) -> list[Company]:
    clauses = ["market_cap_usd IS NOT NULL"]
    params: list[object] = []

    if country:
        clauses.append("country = ?")
        params.append(country.upper())
    if exchange:
        clauses.append("exchange = ?")
        params.append(exchange.upper())
    if min_cap_usd is not None:
        clauses.append("market_cap_usd >= ?")
        params.append(min_cap_usd)
    if max_cap_usd is not None:
        clauses.append("market_cap_usd <= ?")
        params.append(max_cap_usd)

    sql = f"""
        SELECT isin, ticker, exchange, country, name, currency,
               market_cap_local, market_cap_usd
        FROM companies
        WHERE {' AND '.join(clauses)}
        ORDER BY market_cap_usd DESC
    """
    rows = conn.execute(sql, params).fetchall()
    return [Company(*r) for r in rows]


def store_article_for_company(
    conn: sqlite3.Connection,
    company: Company,
    item: NewsItem,
    match_method: str = "ticker",
) -> bool:
    """Returns True if a new article row was inserted; False if deduplicated."""
    canon_url = canonicalize_url(item.url)
    content_hash = compute_content_hash(item.title, item.source, item.published_at_utc)
    now = utc_now_iso()

    with conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO articles (
                canonical_url, content_hash, source, language,
                title, summary, published_at_utc, fetched_at_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                canon_url,
                content_hash,
                item.source,
                item.language,
                item.title.strip(),
                item.summary,
                item.published_at_utc,
                now,
            ),
        )
        inserted = cur.rowcount == 1

        row = conn.execute(
            """
            SELECT id FROM articles
            WHERE canonical_url = ? OR content_hash = ?
            LIMIT 1
            """,
            (canon_url, content_hash),
        ).fetchone()
        if row is None:
            return False

        conn.execute(
            """
            INSERT OR IGNORE INTO company_news (isin, article_id, match_method)
            VALUES (?, ?, ?)
            """,
            (company.isin, row[0], match_method),
        )
        return inserted


def run_ingestion(
    conn: sqlite3.Connection,
    fetcher: NewsFetcher,
    *,
    country: str | None = None,
    exchange: str | None = None,
    min_cap_usd: float | None = None,
    max_cap_usd: float | None = None,
) -> dict[str, int]:
    universe = select_universe(
        conn,
        country=country,
        exchange=exchange,
        min_cap_usd=min_cap_usd,
        max_cap_usd=max_cap_usd,
    )
    stats = {"companies": len(universe), "new_articles": 0, "deduped_or_linked": 0}

    for company in universe:
        for item in fetcher.fetch_for_company(company):
            if store_article_for_company(conn, company, item):
                stats["new_articles"] += 1
            else:
                stats["deduped_or_linked"] += 1
    return stats


if __name__ == "__main__":
    db = init_db(Path("market_news.db"), Path("schema.sql"))
    upsert_companies(
        db,
        [
            Company("US67066G1040", "NVDA", "NASDAQ", "US", "NVIDIA Corp", "USD", 3e12, 3e12),
            Company("PTJMT0AE0001", "JMT", "ENXTL", "PT", "Jeronimo Martins", "EUR", 1.2e10, 1.3e10),
        ],
    )
    summary = run_ingestion(db, DummyNewsFetcher(), min_cap_usd=1e9)
    print(summary)