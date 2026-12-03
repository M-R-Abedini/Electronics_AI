# SPDX-License-Identifier: Apache-2.0
"""Shared canonical types, 6-hour SQLite cache, and per-host rate limiter for Parts Hub adapters."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CACHE_TTL_S = 6 * 3600  # 6-hour lazy hydration cache
DEFAULT_HOST_MIN_INTERVAL_S = 2.1  # >= 2.1s/host polite rate limit for Iranian storefronts
DEFAULT_USER_AGENT = "ElectronicsAI-PartsHub/1.0 (+https://github.com/salitronic/eda-agent)"


@dataclass(frozen=True)
class PriceBreak:
    """Single quantity price break with explicit currency (never implicitly converted)."""

    min_qty: int
    unit_price: float
    currency: str


@dataclass
class PartOffer:
    """Normalized commercial offer from an Iranian store or global distributor."""

    source: str
    status: str = "ok"  # "ok" | "parser_unavailable" | "not_found" | "unavailable"
    fulfillment_mode: str = "unknown"
    # "iran_local_stock" | "iran_import_preorder" | "out_of_stock" | "global_distributor" | "unknown"
    mpn: str = ""
    title: str = ""
    manufacturer: str = ""
    package: str = ""
    url: str = ""
    sku: str = ""
    currency: str = ""  # "IRR" | "TOMAN" | "CNY" | "USD" | ""
    stock_qty: int | None = None
    in_stock: bool = False
    price_breaks: list[PriceBreak] = field(default_factory=list)
    moq: int | None = None
    rohs: str | None = None
    lifecycle_status: str | None = None
    datasheet_url: str | None = None
    raw_availability: str | None = None
    parser_warning: str | None = None
    cached: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def unit_price_for_qty(self, qty: int) -> float | None:
        """Return the applicable unit price for ``qty`` in this offer's native currency."""
        if not self.price_breaks:
            return None
        q = max(1, int(qty))
        ordered = sorted(self.price_breaks, key=lambda b: b.min_qty)
        best = ordered[0].unit_price
        for brk in ordered:
            if q >= brk.min_qty:
                best = brk.unit_price
            else:
                break
        return best

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["price_breaks"] = [asdict(b) for b in self.price_breaks]
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PartOffer:
        raw = dict(data)
        breaks = [
            PriceBreak(
                min_qty=int(b["min_qty"]),
                unit_price=float(b["unit_price"]),
                currency=str(b["currency"]),
            )
            for b in (raw.pop("price_breaks", None) or [])
        ]
        return cls(price_breaks=breaks, **raw)


class HostRateLimiter:
    """Thread-safe per-host minimum interval rate limiter."""

    def __init__(
        self,
        min_interval_s: float = DEFAULT_HOST_MIN_INTERVAL_S,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.min_interval_s = float(min_interval_s)
        self._clock = clock
        self._sleeper = sleeper
        self._lock = threading.Lock()
        self._last_by_host: dict[str, float] = {}

    def wait_for_url(self, url: str) -> float:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        return self.wait_for_host(host)

    def wait_for_host(self, host: str) -> float:
        if self.min_interval_s <= 0.0:
            return 0.0
        with self._lock:
            now = self._clock()
            last = self._last_by_host.get(host)
            waited = 0.0
            if last is not None:
                rem = self.min_interval_s - (now - last)
                if rem > 0.0:
                    self._sleeper(rem)
                    waited = rem
                    now = self._clock()
            self._last_by_host[host] = now
            return waited


class SQLiteHydrationCache:
    """Persistent 6-hour SQLite JSON cache for lazy live product hydration."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        ttl_s: float = DEFAULT_CACHE_TTL_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else None
        self.ttl_s = float(ttl_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._mem: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        if self.db_path is not None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS hydration_cache (
                        source TEXT NOT NULL,
                        cache_key TEXT NOT NULL,
                        fetched_at REAL NOT NULL,
                        payload_json TEXT NOT NULL,
                        PRIMARY KEY (source, cache_key)
                    )
                    """
                )

    def _connect(self) -> sqlite3.Connection:
        assert self.db_path is not None
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def get(self, source: str, cache_key: str) -> dict[str, Any] | None:
        now = self._clock()
        with self._lock:
            if self.db_path is None:
                entry = self._mem.get((source, cache_key))
                if entry is None:
                    return None
                ts, payload = entry
                if now - ts > self.ttl_s:
                    self._mem.pop((source, cache_key), None)
                    return None
                return dict(payload)
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT fetched_at, payload_json FROM hydration_cache WHERE source = ? AND cache_key = ?",
                    (source, cache_key),
                ).fetchone()
                if row is None:
                    return None
                if now - float(row[0]) > self.ttl_s:
                    return None
                return json.loads(row[1])

    def set(self, source: str, cache_key: str, payload: dict[str, Any]) -> None:
        now = self._clock()
        with self._lock:
            if self.db_path is None:
                self._mem[(source, cache_key)] = (now, dict(payload))
                return
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO hydration_cache (source, cache_key, fetched_at, payload_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    (source, cache_key, now, json.dumps(payload, ensure_ascii=False)),
                )


def encode_iri_url(url: str) -> str:
    """Percent-encode non-ASCII IRI characters (e.g. Persian URL slugs) safely for urllib."""
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
    query = urllib.parse.quote(parts.query, safe="=&%:@!$'()*+,;/-._~?")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def fetch_html_default(url: str, *, timeout: float = 20.0) -> str:
    """Default stdlib HTML fetcher (IRI-safe for Persian URLs, never follows decoy links)."""
    safe_url = encode_iri_url(url)
    req = urllib.request.Request(
        safe_url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")
