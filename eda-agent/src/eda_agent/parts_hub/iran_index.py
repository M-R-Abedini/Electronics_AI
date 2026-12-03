# SPDX-License-Identifier: Apache-2.0
"""Tier 1 (<5s) Iranian Market Sitemap-Slug FTS5 Index (Lion Electronic + Javan Electronic).

Fetches ONLY 3 public XML sitemaps (zero product-page crawling):
  1. ``https://lionelectronic.ir/sitemap.xml`` (~6,462 ``/products/<id>-<slug>`` URLs)
  2. ``https://javanelec.com/sitemap.xml`` -> dynamically discovers ``product_sitemap_*.xml``
     (~51,219 ``/shop/product/<id>/<manufacturer>/<en-slug>[/<fa-slug>]`` URLs)

Decodes URL-encoded Persian/English slugs, folds Persian/Arabic characters & digits
(``ي→ی``, ``ك→ک``, ``۰-۹→0-9``, ZWNJ), and bulk-indexes all ~57,685 slugs into SQLite FTS5
in well under 5 seconds.
"""

from __future__ import annotations

import gzip
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .bilingual_parser import normalize_persian_text, parse_bilingual_query

LION_SITEMAP_URL = "https://lionelectronic.ir/sitemap.xml"
JAVAN_SITEMAP_INDEX_URL = "https://javanelec.com/sitemap.xml"

DEFAULT_USER_AGENT = "ElectronicsAI-PartsHub/1.0 (+https://github.com/salitronic/eda-agent)"

_LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.IGNORECASE)
_LION_PRODUCT_RE = re.compile(r"/products?/(\d+)-(.+)$", re.IGNORECASE)
_JAVAN_PRODUCT_RE = re.compile(r"/shop/product/(\d+)/([^/]+)/([^/]+)(?:/(.+))?$", re.IGNORECASE)
_SEP_RE = re.compile(r"[-_/]+")
_NON_ALNUM_COMPACT_RE = re.compile(r"[^a-z0-9]+")
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9\u0600-\u06FF]+")

Fetcher = Callable[[str], str]


@dataclass(frozen=True)
class IranSlugRecord:
    """Single parsed product slug extracted from an Iranian store XML sitemap."""

    store: str  # "lion" | "javan"
    product_id: str
    url: str
    manufacturer: str
    title_en: str
    title_fa: str
    mpn_compact: str
    search_text: str


@dataclass(frozen=True)
class IranSlugHit:
    """Search hit returned by Tier 1 FTS5 slug search (before Tier 2 live hydration)."""

    store: str
    product_id: str
    url: str
    manufacturer: str
    title_en: str
    title_fa: str
    score: float
    matched_by: str


def default_http_fetch(url: str, *, timeout: float = 25.0) -> str:
    """Fetch an XML sitemap URL with gzip compression enabled."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept-Encoding": "gzip, deflate",
            "Accept": "application/xml, text/xml, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        enc = (resp.headers.get("Content-Encoding") or "").lower()
        if enc == "gzip" or url.lower().endswith(".gz"):
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", errors="replace")


def extract_sitemap_locs(xml_text: str) -> list[str]:
    """Fast regex extraction of ``<loc>...</loc>`` URLs from a sitemap XML."""
    return [urllib.parse.unquote(u.strip()) for u in _LOC_RE.findall(xml_text or "")]


def discover_javan_product_sitemaps(index_xml: str) -> list[str]:
    """Extract dynamically-named ``product_sitemap_*.xml`` URLs from Javan's sitemap index."""
    locs = _LOC_RE.findall(index_xml or "")
    out: list[str] = []
    for loc in locs:
        u = loc.strip()
        if "product_sitemap" in u.lower():
            out.append(u)
    return out


def _clean_slug_part(raw: str) -> str:
    decoded = urllib.parse.unquote(raw or "").strip("/")
    spaced = _SEP_RE.sub(" ", decoded)
    return normalize_persian_text(spaced)


def _compact_alnum(text: str) -> str:
    return _NON_ALNUM_COMPACT_RE.sub("", (text or "").lower())


def parse_lion_sitemap_xml(xml_text: str) -> list[IranSlugRecord]:
    """Parse Lion Electronic ``sitemap.xml`` into normalized ``IranSlugRecord`` rows."""
    records: list[IranSlugRecord] = []
    for raw_url in _LOC_RE.findall(xml_text or ""):
        url = raw_url.strip()
        path = urllib.parse.urlsplit(url).path
        m = _LION_PRODUCT_RE.search(path)
        if not m:
            continue
        pid = m.group(1)
        slug_raw = urllib.parse.unquote(m.group(2))
        title_clean = _clean_slug_part(slug_raw)
        # Keep both hyphenated original slug and space-split tokens for MPN + parametric matching
        slug_norm = normalize_persian_text(slug_raw)
        mpn_compact = _compact_alnum(slug_norm)
        search_text = f"{title_clean} {slug_norm} {mpn_compact}".strip()
        records.append(
            IranSlugRecord(
                store="lion",
                product_id=pid,
                url=url,
                manufacturer="",
                title_en=title_clean,
                title_fa="",
                mpn_compact=mpn_compact,
                search_text=search_text,
            )
        )
    return records


def parse_javan_sitemap_xml(xml_text: str) -> list[IranSlugRecord]:
    """Parse a Javan Electronic ``product_sitemap_*.xml`` into normalized ``IranSlugRecord`` rows."""
    records: list[IranSlugRecord] = []
    for raw_url in _LOC_RE.findall(xml_text or ""):
        url = raw_url.strip()
        path = urllib.parse.urlsplit(url).path
        m = _JAVAN_PRODUCT_RE.search(path)
        if not m:
            continue
        pid = m.group(1)
        maker = _clean_slug_part(m.group(2))
        en_raw = urllib.parse.unquote(m.group(3))
        fa_raw = urllib.parse.unquote(m.group(4) or "")
        title_en = _clean_slug_part(en_raw)
        title_fa = _clean_slug_part(fa_raw) if fa_raw else ""
        mpn_compact = _compact_alnum(en_raw)
        parts = [title_en, title_fa, maker, normalize_persian_text(en_raw), mpn_compact]
        search_text = " ".join(p for p in parts if p)
        records.append(
            IranSlugRecord(
                store="javan",
                product_id=pid,
                url=url,
                manufacturer=maker,
                title_en=title_en,
                title_fa=title_fa,
                mpn_compact=mpn_compact,
                search_text=search_text,
            )
        )
    return records


def _escape_fts_token(token: str) -> str:
    clean = token.replace('"', "").strip()
    if not clean:
        return ""
    return f'"{clean}"*' if len(clean) >= 3 else f'"{clean}"'


class IranSlugIndex:
    """SQLite FTS5 index over Iranian store product slugs (Lion + Javan)."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            uri = f"file:{self.db_path.as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            DROP TABLE IF EXISTS iran_slugs_fts;
            DROP TABLE IF EXISTS iran_slugs;
            DROP TABLE IF EXISTS meta;

            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE iran_slugs (
                id INTEGER PRIMARY KEY,
                store TEXT NOT NULL,
                product_id TEXT NOT NULL,
                url TEXT NOT NULL,
                manufacturer TEXT NOT NULL DEFAULT '',
                title_en TEXT NOT NULL DEFAULT '',
                title_fa TEXT NOT NULL DEFAULT '',
                mpn_compact TEXT NOT NULL DEFAULT '',
                search_text TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE iran_slugs_fts USING fts5(
                search_text,
                content='iran_slugs',
                content_rowid='id',
                tokenize='unicode61 remove_diacritics 2'
            );
            """
        )

    def index_records(
        self,
        records: Iterable[IranSlugRecord],
        *,
        extra_meta: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Bulk-index ``IranSlugRecord`` rows into SQLite FTS5 (<5s for 57,685+ rows)."""
        t0 = time.perf_counter()
        rows = [
            (
                r.store,
                r.product_id,
                r.url,
                r.manufacturer,
                r.title_en,
                r.title_fa,
                r.mpn_compact,
                r.search_text,
            )
            for r in records
        ]

        # Build atomically into a sibling temp DB then replace, avoiding partial state.
        tmp_path = self.db_path.with_suffix(self.db_path.suffix + ".tmp")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if tmp_path.exists():
            tmp_path.unlink()

        conn = sqlite3.connect(str(tmp_path))
        try:
            conn.execute("PRAGMA journal_mode = OFF")
            conn.execute("PRAGMA synchronous = OFF")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA cache_size = -64000")
            self._init_schema(conn)

            with conn:
                conn.executemany(
                    """
                    INSERT INTO iran_slugs (
                        store, product_id, url, manufacturer,
                        title_en, title_fa, mpn_compact, search_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                conn.execute(
                    "INSERT INTO iran_slugs_fts(iran_slugs_fts) VALUES('rebuild')"
                )
                conn.execute("CREATE INDEX idx_iran_slugs_store ON iran_slugs(store)")
                conn.execute("CREATE INDEX idx_iran_slugs_mpn ON iran_slugs(mpn_compact)")

                lion_count = sum(1 for r in rows if r[0] == "lion")
                javan_count = sum(1 for r in rows if r[0] == "javan")
                elapsed = time.perf_counter() - t0
                meta = {
                    "indexed_at": datetime.now(UTC).isoformat(),
                    "total_count": str(len(rows)),
                    "lion_count": str(lion_count),
                    "javan_count": str(javan_count),
                    "index_seconds": f"{elapsed:.4f}",
                }
                if extra_meta:
                    meta.update({k: str(v) for k, v in extra_meta.items()})
                conn.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", meta.items())
        finally:
            conn.close()

        tmp_path.replace(self.db_path)
        total_elapsed = time.perf_counter() - t0
        return {
            "db_path": str(self.db_path),
            "total_count": len(rows),
            "lion_count": lion_count,
            "javan_count": javan_count,
            "index_seconds": round(total_elapsed, 4),
        }

    def index_from_xml_blobs(
        self,
        *,
        lion_xml: str = "",
        javan_product_xmls: Iterable[str] = (),
        extra_meta: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Parse Lion + Javan XML strings and build the FTS5 index (returns exact timing)."""
        t0 = time.perf_counter()
        records: list[IranSlugRecord] = []
        if lion_xml:
            records.extend(parse_lion_sitemap_xml(lion_xml))
        for jxml in javan_product_xmls:
            if jxml:
                records.extend(parse_javan_sitemap_xml(jxml))
        parse_s = time.perf_counter() - t0
        stats = self.index_records(records, extra_meta=extra_meta)
        stats["parse_seconds"] = round(parse_s, 4)
        stats["total_build_seconds"] = round(time.perf_counter() - t0, 4)
        return stats

    def refresh_from_sitemaps(
        self,
        *,
        fetcher: Fetcher | None = None,
        timeout: float = 25.0,
        lion_url: str = LION_SITEMAP_URL,
        javan_index_url: str = JAVAN_SITEMAP_INDEX_URL,
    ) -> dict[str, Any]:
        """Fetch ONLY the 3 live sitemap XMLs (in parallel) and rebuild the FTS5 index."""
        fetch_fn = fetcher or (lambda u: default_http_fetch(u, timeout=timeout))
        t0 = time.perf_counter()

        # Fetch Lion sitemap and Javan sitemap index concurrently, then Javan product sitemaps in parallel.
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_lion = pool.submit(fetch_fn, lion_url)
            f_jidx = pool.submit(fetch_fn, javan_index_url)
            javan_idx_xml = f_jidx.result()
            javan_sub_urls = discover_javan_product_sitemaps(javan_idx_xml)
            f_jsubs = [pool.submit(fetch_fn, u) for u in javan_sub_urls]
            lion_xml = f_lion.result()
            javan_xmls = [f.result() for f in f_jsubs]

        fetch_s = time.perf_counter() - t0
        stats = self.index_from_xml_blobs(
            lion_xml=lion_xml,
            javan_product_xmls=javan_xmls,
            extra_meta={
                "fetch_seconds": f"{fetch_s:.4f}",
                "javan_sitemap_count": str(len(javan_sub_urls)),
            },
        )
        stats["fetch_seconds"] = round(fetch_s, 4)
        stats["javan_sitemap_urls"] = javan_sub_urls
        return stats

    def stats(self) -> dict[str, Any]:
        """Return stored index metadata and counts."""
        if not self.db_path.is_file():
            return {"exists": False, "db_path": str(self.db_path), "total_count": 0}
        conn = self._connect(readonly=True)
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            return {
                "exists": True,
                "db_path": str(self.db_path),
                "total_count": int(meta.get("total_count", "0")),
                "lion_count": int(meta.get("lion_count", "0")),
                "javan_count": int(meta.get("javan_count", "0")),
                "index_seconds": float(meta.get("index_seconds", "0.0")),
                "indexed_at": meta.get("indexed_at"),
            }
        finally:
            conn.close()

    def search(
        self,
        query: str,
        *,
        store: str | None = None,
        limit: int = 20,
    ) -> list[IranSlugHit]:
        """Search indexed Iranian slugs using bilingual query normalization + MPN exact boost."""
        if not self.db_path.is_file() or not (query or "").strip():
            return []

        bq = parse_bilingual_query(query)
        conn = self._connect(readonly=True)
        try:
            hits_by_url: dict[str, IranSlugHit] = {}

            # 1. Exact/prefix MPN lookup on mpn_compact (instant indexed lookup!)
            for cand in bq.mpn_candidates:
                comp = _compact_alnum(cand)
                if len(comp) < 3:
                    continue
                sql = (
                    "SELECT store, product_id, url, manufacturer, title_en, title_fa, mpn_compact "
                    "FROM iran_slugs WHERE mpn_compact LIKE ?"
                )
                params: list[Any] = [f"{comp}%"]
                if store:
                    sql += " AND store = ?"
                    params.append(store)
                sql += " LIMIT ?"
                params.append(limit * 2)
                for row in conn.execute(sql, params):
                    exact = row["mpn_compact"] == comp
                    sc = 100.0 if exact else 85.0
                    # Bonus if package or value hint also appears in title
                    low_title = f"{row['title_en']} {row['title_fa']}".lower()
                    if bq.package_hint and bq.package_hint.lower().replace("-", "") in _compact_alnum(low_title):
                        sc += 10.0
                    prev = hits_by_url.get(row["url"])
                    if prev is None or sc > prev.score:
                        hits_by_url[row["url"]] = IranSlugHit(
                            store=row["store"],
                            product_id=row["product_id"],
                            url=row["url"],
                            manufacturer=row["manufacturer"],
                            title_en=row["title_en"],
                            title_fa=row["title_fa"],
                            score=round(sc, 3),
                            matched_by="mpn_exact" if exact else "mpn_prefix",
                        )

            # 2. FTS5 search using normalized English + Persian tokens
            # Build clean token sets: prefer parametric English tokens + package + value + original Persian
            en_tokens = _FTS_TOKEN_RE.findall(bq.english_query)
            fa_tokens = _FTS_TOKEN_RE.findall(bq.normalized_persian)

            # Expand values like "10kOhm" -> also match "10k" and "10" + "کیلو" in slugs!
            query_variants: list[tuple[str, float, str]] = []
            if en_tokens:
                expanded_en: list[str] = []
                for tok in en_tokens:
                    low = tok.lower()
                    if low.endswith("ohm") and len(low) > 3:
                        # "10kohm" -> match ("10kohm" OR "10k")
                        short = tok[:-3]
                        expanded_en.append(f'({_escape_fts_token(tok)} OR {_escape_fts_token(short)})')
                    elif low in ("smd", "smt"):
                        expanded_en.append('("smd" OR "smt")')
                    else:
                        esc = _escape_fts_token(tok)
                        if esc:
                            expanded_en.append(esc)
                if expanded_en:
                    query_variants.append((" AND ".join(expanded_en), 60.0, "fts_en_and"))

            if bq.persian_detected and fa_tokens:
                fa_terms = [_escape_fts_token(t) for t in fa_tokens if len(t) >= 2]
                if fa_terms:
                    query_variants.append((" AND ".join(fa_terms), 55.0, "fts_fa_and"))

            # Broad fallback combining core tokens with OR if AND returns fewer than limit
            core_tokens: list[str] = []
            for tok in (*bq.mpn_candidates, *en_tokens, *fa_tokens):
                low = tok.lower()
                if low in ("resistor", "capacitor", "inductor", "smd", "ic", "دی", "ام", "اس"):
                    continue
                if len(low) >= 2:
                    esc = _escape_fts_token(tok)
                    if esc and esc not in core_tokens:
                        core_tokens.append(esc)
                        if low.endswith("ohm") and len(low) > 3:
                            core_tokens.append(_escape_fts_token(tok[:-3]))
            if core_tokens:
                query_variants.append((" OR ".join(core_tokens[:10]), 30.0, "fts_bilingual_or"))

            pkg_compact = _compact_alnum(bq.package_hint or "")
            val_compacts = [_compact_alnum(v.replace("Ohm", "")) for v in bq.value_hints if v]

            for fts_expr, base_score, label in query_variants:
                if label == "fts_bilingual_or" and len(hits_by_url) >= limit:
                    break
                sql = (
                    "SELECT s.store, s.product_id, s.url, s.manufacturer, s.title_en, s.title_fa, "
                    "       s.mpn_compact, bm25(iran_slugs_fts) AS rank "
                    "FROM iran_slugs_fts "
                    "JOIN iran_slugs s ON s.id = iran_slugs_fts.rowid "
                    "WHERE iran_slugs_fts MATCH ?"
                )
                params = [fts_expr]
                if store:
                    sql += " AND s.store = ?"
                    params.append(store)
                sql += " ORDER BY rank LIMIT ?"
                params.append(limit * 3)
                try:
                    rows = conn.execute(sql, params).fetchall()
                except sqlite3.OperationalError:
                    continue
                for row in rows:
                    # bm25 is negative (more negative = better in FTS5)
                    bm = max(-50.0, min(0.0, float(row["rank"] or 0.0)))
                    sc = base_score + (-bm) * 0.5
                    hay = _compact_alnum(f"{row['title_en']} {row['title_fa']}")
                    if pkg_compact and pkg_compact in hay:
                        sc += 12.0
                    for vc in val_compacts:
                        if vc and vc in hay:
                            sc += 10.0
                    prev = hits_by_url.get(row["url"])
                    if prev is None or sc > prev.score:
                        hits_by_url[row["url"]] = IranSlugHit(
                            store=row["store"],
                            product_id=row["product_id"],
                            url=row["url"],
                            manufacturer=row["manufacturer"],
                            title_en=row["title_en"],
                            title_fa=row["title_fa"],
                            score=round(sc, 3),
                            matched_by=label,
                        )

            ranked = sorted(hits_by_url.values(), key=lambda h: (-h.score, h.store, h.url))
            return ranked[:limit]
        finally:
            conn.close()
