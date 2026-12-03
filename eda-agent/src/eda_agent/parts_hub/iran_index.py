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
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9\u0600-\u06FF]+(?:\.[0-9]+)?[A-Za-z]*")
_DECIMAL_UNIT_RE = re.compile(
    r"^(\d+)\.(\d+)(kohm|mohm|ohm|uf|nf|pf|uh|mh|nh|v|a|w|k|m|r)$",
    re.IGNORECASE,
)
_PACKAGING_SUFFIX_RE = re.compile(
    r"(trpbf|pbf|nopb|dgkr|dbvr|idbvr|dr|tr|g4|e3)$",
    re.IGNORECASE,
)
_PACKAGE_ONLY_OR_SKIP = frozenset({
    "0201", "0402", "0603", "0805", "1206", "1210", "2010", "2512",
    "soic", "sop", "tssop", "ssop", "msop", "qfn", "qfp", "lqfp", "tqfp",
    "sot", "sod", "dip", "to", "sma", "smb", "smc", "d2pak", "dpak",
    "soic8", "soic16", "sot23", "sod123", "sod323", "to220", "to252", "to263",
    "8", "16", "23", "123", "220", "252", "263", "3", "4", "5", "6",
})

# English + Persian category discriminators so a resistor query never ranks a capacitor/op-amp.
_CATEGORY_MARKERS: dict[str, dict[str, tuple[str, ...]]] = {
    "resistor": {
        "positive": ("resistor", "مقاومت", "ohm", "ohms", "اهم", "rc0402", "rc0603", "rc0805", "rc1206", "cr0603", "cr0805", "cr1206"),
        "negative": ("capacitor", "خازن", "inductor", "سلف", "diode", "دیود", "zener", "زنر", "mosfet", "ماسفت", "opamp", "اپ امپ", "transistor", "ترانزیستور", "led", "ال ای دی", "connector", "کانکتور", "fuse", "فیوز", "regulator", "رگولاتور", "microcontroller", "میکروکنترلر"),
        "fts_or": '("resistor" OR "مقاومت")',
    },
    "capacitor": {
        "positive": ("capacitor", "خازن", "mlcc", "electrolytic", "tantalum", "ceramic", "polyester", "فاراد", "nf", "uf", "pf"),
        "negative": ("resistor", "مقاومت", "inductor", "سلف", "diode", "دیود", "mosfet", "ماسفت", "opamp", "transistor", "ترانزیستور", "led", "connector", "کانکتور", "fuse", "فیوز"),
        "fts_or": '("capacitor" OR "خازن")',
    },
    "inductor": {
        "positive": ("inductor", "سلف", "choke", "چوک", "ferrite", "فریت", "bead", "هانری", "هنری", "uh", "mh"),
        "negative": ("resistor", "مقاومت", "capacitor", "خازن", "diode", "دیود", "mosfet", "opamp", "led"),
        "fts_or": '("inductor" OR "سلف" OR "choke" OR "ferrite")',
    },
    "led": {
        "positive": ("led", "ال ای دی", "light emitting", "دیود نورانی"),
        "negative": ("resistor", "مقاومت", "capacitor", "خازن", "inductor", "سلف", "mosfet", "ماسفت", "opamp", "regulator"),
        "fts_or": '("led" OR "ال ای دی")',
    },
    "diode": {
        "positive": ("diode", "دیود", "zener", "زنر", "schottky", "شاتکی", "tvs", "rectifier", "یکسو", "1n4", "bav", "bat", "bzx", "smaj", "smbj", "ss14", "ss34", "us1"),
        "negative": ("resistor", "مقاومت", "capacitor", "خازن", "inductor", "سلف", "opamp", "connector", "کانکتور", "fuse", "فیوز"),
        "fts_or": '("diode" OR "دیود" OR "zener" OR "زنر" OR "schottky" OR "tvs")',
    },
    "potentiometer": {
        "positive": ("potentiometer", "پتانسیومتر", "trimmer", "trimpot", "مولتی ترن", "ترایمر", "ولوم"),
        "negative": ("capacitor", "خازن", "diode", "دیود", "mosfet", "led", "connector", "fuse"),
        "fts_or": '("potentiometer" OR "پتانسیومتر" OR "trimmer" OR "trimpot")',
    },
    "fuse": {
        "positive": ("fuse", "فیوز", "holder", "جا فیوز", "جافیوز", "ptc", "polyfuse"),
        "negative": ("resistor", "مقاومت", "capacitor", "خازن", "diode", "mosfet", "opamp", "led"),
        "fts_or": '("fuse" OR "فیوز")',
    },
}


def _infer_query_category(english_query: str, original_query: str = "") -> str | None:
    low = f" {english_query} {original_query} ".lower()
    if any(k in low for k in ("potentiometer", "trimpot", "trimmer", "پتانسیومتر")):
        return "potentiometer"
    if any(k in low for k in (" fuse", "فیوز")):
        return "fuse"
    if re.search(r"\bled\b|ال ای دی", low):
        return "led"
    if any(k in low for k in ("zener", "schottky", "diode", "tvs", "دیود", "زنر", "شاتکی")):
        return "diode"
    if any(k in low for k in ("resistor", "مقاومت")):
        return "resistor"
    if any(k in low for k in ("capacitor", "خازن")):
        return "capacitor"
    if any(k in low for k in ("inductor", "choke", "ferrite", "سلف", "چوک")):
        return "inductor"
    return None


def _slug_matches_marker(hay_lower: str, marker: str) -> bool:
    if len(marker) <= 3 and marker.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(marker)}(?![a-z0-9])", hay_lower))
    return marker in hay_lower


def _category_adjustment(category: str | None, title_en: str, title_fa: str, *, strict: bool) -> tuple[float, bool]:
    """Return ``(score_delta, keep)`` evaluating category consistency of a slug hit."""
    if not category or category not in _CATEGORY_MARKERS:
        return 0.0, True
    spec = _CATEGORY_MARKERS[category]
    hay = f" {title_en} {title_fa} ".lower()
    pos = any(_slug_matches_marker(hay, m) for m in spec["positive"])
    neg = any(_slug_matches_marker(hay, m) for m in spec["negative"])
    if neg and not pos:
        return (-55.0, not strict)
    if pos:
        delta = 18.0
        # Penalize multi-element resistor arrays when searching for a discrete resistor
        if category == "resistor" and ("array" in hay or "network" in hay or "اری" in hay or "شبکه" in hay):
            delta -= 14.0
        return delta, True
    # Neither explicitly positive nor conflicting: keep with mild penalty if strict passive category
    return (-12.0 if strict else 0.0), True


def _expand_fts_token(tok: str) -> str:
    """Expand electronics value/unit tokens to match Lion & Javan slug tokenizations."""
    low = tok.lower()
    m_dec = _DECIMAL_UNIT_RE.match(low)
    if m_dec:
        whole, frac, unit = m_dec.group(1), m_dec.group(2), m_dec.group(3)
        variants: list[str] = [_escape_fts_token(tok)]
        if unit in ("kohm", "mohm", "ohm"):
            short_u = "" if unit == "ohm" else unit[0]
            # Match e.g. "4.7kohm"*, "4.7k"*, "4k7"*, AND URL-split ("4" "7kohm"*) / ("4" "7k"*)
            variants.append(f'("{whole}" "{frac}{unit}"*)')
            if short_u:
                variants.append(_escape_fts_token(f"{whole}.{frac}{short_u}"))
                variants.append(_escape_fts_token(f"{whole}{short_u}{frac}"))
                variants.append(f'("{whole}" "{frac}{short_u}"*)')
            else:
                variants.append(_escape_fts_token(f"{whole}r{frac}"))
                variants.append(f'("{whole}" "{frac}ohm"*)')
        elif unit == "uf" and whole == "0" and frac == "1":
            variants.extend([_escape_fts_token("100nf"), f'("{whole}" "{frac}uf"*)'])
        elif unit == "uf" and whole == "0" and frac == "01":
            variants.extend([_escape_fts_token("10nf"), f'("{whole}" "{frac}uf"*)'])
        elif unit == "v":
            variants.append(_escape_fts_token(f"{whole}v{frac}"))
            variants.append(f'("{whole}" "{frac}v"*)')
        else:
            variants.append(f'("{whole}" "{frac}{unit}"*)')
        dedup = list(dict.fromkeys(v for v in variants if v))
        return f"({' OR '.join(dedup)})"
    if low.endswith("ohm") and len(low) > 3:
        short = tok[:-3]
        if short.isdigit():
            # e.g. "330ohm" -> match "330ohm"*, "330r", OR ("330" "اهم")
            return f'({_escape_fts_token(tok)} OR {_escape_fts_token(short + "r")} OR ("{short}" "اهم"))'
        return f'({_escape_fts_token(tok)} OR {_escape_fts_token(short)})'
    if low in ("smd", "smt"):
        return '("smd" OR "smt")'
    return _escape_fts_token(tok)


def _safe_mpn_base(compact: str) -> str | None:
    """Strip ONLY trailing packaging/RoHS suffixes (never voltage/grade identifiers)."""
    stripped = _PACKAGING_SUFFIX_RE.sub("", compact)
    if stripped != compact and len(stripped) >= 5:
        return stripped
    # TI/Analog SOIC grade suffix like INA126UA -> INA126U (preserve >=6 chars so voltage/family stays intact)
    if len(compact) >= 7 and compact.endswith("ua") and compact[-3].isdigit():
        return compact[:-1]
    return None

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
        expected_category: str | None = None,
        strict_category: bool = False,
    ) -> list[IranSlugHit]:
        """Search indexed Iranian slugs using bilingual query normalization + MPN exact boost."""
        if not self.db_path.is_file() or not (query or "").strip():
            return []

        bq = parse_bilingual_query(query)
        eff_cat = expected_category or _infer_query_category(bq.english_query, query)
        strict_cat = bool(strict_category or (expected_category is not None))
        conn = self._connect(readonly=True)
        try:
            hits_by_url: dict[str, IranSlugHit] = {}

            # 1. Exact/prefix MPN lookup on mpn_compact (instant indexed lookup!)
            for cand in bq.mpn_candidates:
                comp = _compact_alnum(cand)
                if len(comp) < 3:
                    continue
                lookup_terms: list[tuple[str, float, str]] = [(comp, 100.0, "mpn_prefix")]
                base = _safe_mpn_base(comp)
                if base:
                    lookup_terms.append((base, 74.0, "mpn_base_family"))
                for term_comp, base_sc, match_kind in lookup_terms:
                    sql = (
                        "SELECT store, product_id, url, manufacturer, title_en, title_fa, mpn_compact "
                        "FROM iran_slugs WHERE mpn_compact LIKE ?"
                    )
                    params: list[Any] = [f"{term_comp}%"]
                    if store:
                        sql += " AND store = ?"
                        params.append(store)
                    sql += " LIMIT ?"
                    params.append(limit * 2)
                    for row in conn.execute(sql, params):
                        cat_delta, keep = _category_adjustment(
                            eff_cat, row["title_en"], row["title_fa"], strict=strict_cat
                        )
                        if not keep:
                            continue
                        exact = row["mpn_compact"] == comp
                        sc = 100.0 if exact else (85.0 if match_kind == "mpn_prefix" else base_sc)
                        sc += cat_delta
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
                                matched_by="mpn_exact" if exact else match_kind,
                            )

            # 2. FTS5 search using normalized English + Persian tokens
            en_tokens = _FTS_TOKEN_RE.findall(bq.english_query)
            fa_tokens = _FTS_TOKEN_RE.findall(bq.normalized_persian)

            query_variants: list[tuple[str, float, str]] = []
            if en_tokens:
                expanded_en: list[str] = []
                for tok in en_tokens:
                    low = tok.lower()
                    if eff_cat and eff_cat in _CATEGORY_MARKERS and low == eff_cat:
                        expanded_en.append(_CATEGORY_MARKERS[eff_cat]["fts_or"])
                    else:
                        esc = _expand_fts_token(tok)
                        if esc:
                            expanded_en.append(esc)
                if expanded_en:
                    query_variants.append((" AND ".join(expanded_en), 60.0, "fts_en_and"))
                # If query includes both category + value + package, also try category + value
                # (dropping strict package so e.g. 0805 resistor still surfaces when 1206 isn't stocked)
                if eff_cat and eff_cat in _CATEGORY_MARKERS and bq.package_hint:
                    pkg_low = bq.package_hint.lower()
                    no_pkg = [
                        _CATEGORY_MARKERS[eff_cat]["fts_or"] if t.lower() == eff_cat else _expand_fts_token(t)
                        for t in en_tokens
                        if t.lower() != pkg_low and t.lower() not in ("smd", "smt")
                    ]
                    no_pkg = [x for x in no_pkg if x]
                    if len(no_pkg) >= 2:
                        query_variants.append((" AND ".join(no_pkg), 48.0, "fts_cat_val_and"))

            if bq.persian_detected and fa_tokens:
                fa_terms = [_escape_fts_token(t) for t in fa_tokens if len(t) >= 2]
                if fa_terms:
                    query_variants.append((" AND ".join(fa_terms), 55.0, "fts_fa_and"))

            # Broad fallback combining core tokens with OR if AND returns fewer than limit
            # When the query contains an explicit semiconductor/IC MPN (e.g. INA241A3IDR, IPP023N10N5, SMCJ54A),
            # never fall back to bare package tokens ("SOIC", "TO", "220", "SMC") that match unrelated parts!
            has_explicit_mpn = bool(bq.mpn_candidates)
            core_tokens: list[str] = []
            for tok in (*bq.mpn_candidates, *en_tokens, *fa_tokens):
                low = tok.lower()
                if low in ("resistor", "capacitor", "inductor", "diode", "led", "fuse", "potentiometer", "smd", "ic", "دی", "ام", "اس"):
                    continue
                if has_explicit_mpn and (low in _PACKAGE_ONLY_OR_SKIP or (bq.package_hint and low == bq.package_hint.lower())):
                    continue
                if len(low) >= 2:
                    esc = _expand_fts_token(tok)
                    if esc and esc not in core_tokens:
                        core_tokens.append(esc)
            if core_tokens:
                or_clause = " OR ".join(core_tokens[:10])
                if eff_cat and eff_cat in _CATEGORY_MARKERS:
                    cat_clause = _CATEGORY_MARKERS[eff_cat]["fts_or"]
                    query_variants.append((f"{cat_clause} AND ({or_clause})", 34.0, "fts_cat_or"))
                elif not has_explicit_mpn:
                    query_variants.append((or_clause, 30.0, "fts_bilingual_or"))
                else:
                    # Explicit MPN query: only OR across the MPN candidate tokens themselves (never generic words)
                    mpn_or = [
                        _escape_fts_token(m)
                        for m in bq.mpn_candidates
                        if len(_compact_alnum(m)) >= 4
                    ]
                    if mpn_or:
                        query_variants.append((" OR ".join(mpn_or[:6]), 30.0, "fts_mpn_or"))

            pkg_compact = _compact_alnum(bq.package_hint or "")
            val_compacts = [_compact_alnum(v.replace("Ohm", "")) for v in bq.value_hints if v]
            # Extract integer value tokens (e.g. "3k" from "3kOhm") to penalize decimal mismatch ("3 3kohms")
            int_unit_vals: list[tuple[str, str]] = []
            for t in en_tokens:
                m_iv = re.match(r"^(\d+)(kohm|mohm|ohm|uf|nf|pf)$", t, re.IGNORECASE)
                if m_iv:
                    int_unit_vals.append((m_iv.group(1), m_iv.group(2).lower()))

            for fts_expr, base_score, label in query_variants:
                if label in ("fts_bilingual_or", "fts_cat_or") and len(hits_by_url) >= limit:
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
                    cat_delta, keep = _category_adjustment(
                        eff_cat, row["title_en"], row["title_fa"], strict=strict_cat
                    )
                    if not keep:
                        continue
                    bm = max(-50.0, min(0.0, float(row["rank"] or 0.0)))
                    sc = base_score + (-bm) * 0.5 + cat_delta
                    hay = _compact_alnum(f"{row['title_en']} {row['title_fa']}")
                    if pkg_compact and pkg_compact in hay:
                        sc += 12.0
                    for vc in val_compacts:
                        if vc and vc in hay:
                            sc += 10.0
                    low_en = f" {row['title_en']} ".lower()
                    for num_s, unit_s in int_unit_vals:
                        # Penalize decimal split like "3 3kohms" when exact integer "3kohms" was requested
                        if re.search(rf"\b\d+\s+{re.escape(num_s)}{re.escape(unit_s)}", low_en):
                            sc -= 22.0
                        elif re.search(rf"(?<!\d\s)\b{re.escape(num_s)}{re.escape(unit_s)}s?\b", low_en):
                            sc += 12.0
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
