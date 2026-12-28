PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS companies (
    isin              TEXT PRIMARY KEY,
    ticker            TEXT NOT NULL,
    exchange          TEXT NOT NULL,          -- e.g. NASDAQ, ENXTPA, ENXTL, XETRA
    country           TEXT NOT NULL,          -- ISO-2: US, PT, FR, DE
    name              TEXT NOT NULL,
    currency          TEXT NOT NULL DEFAULT 'USD',
    market_cap_local  REAL,
    market_cap_usd    REAL,
    updated_at_utc    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_companies_filter
    ON companies (country, exchange, market_cap_usd);

CREATE TABLE IF NOT EXISTS articles (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_url     TEXT NOT NULL UNIQUE,
    content_hash      TEXT NOT NULL UNIQUE,   -- sha256(normalized_title + source_domain + day)
    source            TEXT NOT NULL,
    language          TEXT NOT NULL DEFAULT 'en',
    title             TEXT NOT NULL,
    summary           TEXT,
    published_at_utc  TEXT NOT NULL,
    fetched_at_utc    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS company_news (
    isin              TEXT NOT NULL REFERENCES companies(isin) ON DELETE CASCADE,
    article_id        INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    match_method      TEXT NOT NULL DEFAULT 'ticker', -- isin | ticker | alias
    PRIMARY KEY (isin, article_id)
);

CREATE INDEX IF NOT EXISTS idx_company_news_article
    ON company_news (article_id);