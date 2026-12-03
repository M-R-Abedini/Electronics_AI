# SPDX-License-Identifier: Apache-2.0
"""Direct product-URL and authorized local-catalog adapter for ISEE (isee.sisoog.com).

Strictly respects robots.txt: ONLY direct public ``https://isee.sisoog.com/products/<id>/...``
URLs or explicitly provided local JSON/JSONL catalog snapshots are supported. Sitemap crawling
and search-endpoint scraping are explicitly refused.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from ..bilingual_parser import normalize_persian_text
from ._base import (
    DEFAULT_CACHE_TTL_S,
    DEFAULT_HOST_MIN_INTERVAL_S,
    HostRateLimiter,
    PartOffer,
    PriceBreak,
    SQLiteHydrationCache,
    fetch_html_default,
)

ISEE_HOST = "isee.sisoog.com"


class _SimplePage(HTMLParser):
    def __init__(self, source: str) -> None:
        super().__init__()
        self.products: list[dict[str, Any]] = []
        self.visible: list[str] = []
        self._script = False
        self._jsonld = False
        self._style = False
        self._buffer: list[str] = []
        self.feed(source or "")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        vals = dict(attrs)
        if tag == "script":
            self._script = True
            self._jsonld = (vals.get("type") or "").lower() == "application/ld+json"
            self._buffer = []
        elif tag == "style":
            self._style = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            if self._jsonld:
                try:
                    self._collect(json.loads("".join(self._buffer)))
                except (ValueError, TypeError):
                    pass
            self._script = self._jsonld = False
        elif tag == "style":
            self._style = False

    def handle_data(self, data: str) -> None:
        if self._script:
            if self._jsonld:
                self._buffer.append(data)
        elif not self._style and data.strip():
            self.visible.append(" ".join(data.split()))

    def _collect(self, value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                self._collect(item)
        elif isinstance(value, dict):
            kind = value.get("@type", "")
            if kind == "Product" or (isinstance(kind, list) and "Product" in kind):
                self.products.append(value)
            self._collect(value.get("@graph", []))


def _safe_url(raw: str | None, base: str) -> str:
    if not raw:
        return base
    joined = urllib.parse.urljoin(base, raw.strip())
    parsed = urllib.parse.urlsplit(joined)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return joined
    return base


def _parse_number(raw: Any) -> float | None:
    if raw is None:
        return None
    s = normalize_persian_text(str(raw)).replace(",", "").replace(" ", "")
    m = re.search(r"\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def parse_isee_html(source: str, url: str) -> list[PartOffer]:
    """Parse displayed seller rows from an ISEE product page, preserving TOMAN vs IRR explicitly."""
    page = _SimplePage(source)
    name = ""
    if page.products:
        name = str(page.products[0].get("mpn") or page.products[0].get("name") or "")

    def _element(block: str, css: str) -> str:
        found = re.search(
            r'<(?:span|a)\b[^>]*class=["\'][^"\']*\b'
            + re.escape(css)
            + r'\b[^"\']*["\'][^>]*>(.*?)</(?:span|a)>',
            block,
            re.DOTALL | re.IGNORECASE,
        )
        return " ".join(_SimplePage(found[1]).visible) if found else ""

    offers: list[PartOffer] = []
    seen: set[tuple[str, str, str]] = set()
    for block in re.findall(
        r'<tr\b[^>]*class=["\'][^"\']*seller-table__content[^"\']*["\'][^>]*>.*?</tr>',
        source or "",
        re.DOTALL | re.IGNORECASE,
    ):
        vendor = _element(block, "seller-name")
        title = _element(block, "seller-code") or name
        price_text = normalize_persian_text(_element(block, "seller-price"))
        currency = "TOMAN" if "تومان" in price_text else ("IRR" if "ریال" in price_text else "")
        price_val = (
            _parse_number(price_text.replace("تومان", "").replace("ریال", "").strip())
            if currency
            else None
        )
        in_stock = "seller-available" in block and "seller-not-available" not in block
        is_oos = "seller-not-available" in block
        link = re.search(
            r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*class=["\'][^"\']*seller-buy-btn',
            block,
            re.DOTALL | re.IGNORECASE,
        )
        product_url = _safe_url(link[1], url) if link else url
        key = (vendor, title, product_url)
        if key in seen:
            continue
        seen.add(key)

        breaks = (
            [PriceBreak(min_qty=1, unit_price=price_val, currency=currency)]
            if price_val is not None and currency
            else []
        )
        offers.append(
            PartOffer(
                source="isee",
                status="ok",
                fulfillment_mode="iran_local_stock" if in_stock else ("out_of_stock" if is_oos else "unknown"),
                mpn=title,
                title=title,
                url=product_url,
                currency=currency,
                stock_qty=None,
                in_stock=in_stock,
                price_breaks=breaks,
                moq=1 if breaks else None,
                raw_availability="InStock" if in_stock else ("OutOfStock" if is_oos else "Unknown"),
                extra={
                    "vendor": vendor or None,
                    "source_url": url,
                    "price_stale_warning": bool(_element(block, "seller-outOfDateLabel")),
                },
            )
        )
    return offers


def validate_isee_direct_product_url(url: str) -> str | None:
    """Validate that ``url`` is a direct ``https://isee.sisoog.com/products/<id>/...`` URL.

    Returns an error string if rejected (e.g., sitemap/search/off-host crawl attempt), else None.
    """
    parsed = urllib.parse.urlsplit((url or "").strip())
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != ISEE_HOST:
        return f"Only direct https://{ISEE_HOST}/products/... URLs are allowed."
    if not re.match(r"^/products/\d+", parsed.path or "", re.IGNORECASE):
        return (
            "ISEE crawling/sitemap/search URLs are prohibited; supply a direct "
            "https://isee.sisoog.com/products/<id>/... URL or an authorized local catalog."
        )
    return None


class IseeAdapter:
    """Direct-URL & local-catalog adapter for isee.sisoog.com (zero crawling)."""

    def __init__(
        self,
        *,
        local_catalog_path: Path | str | None = None,
        cache_path: Path | str | None = None,
        cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
        min_interval_s: float = DEFAULT_HOST_MIN_INTERVAL_S,
        fetcher: Callable[[str], str] | None = None,
        rate_limiter: HostRateLimiter | None = None,
    ) -> None:
        self.local_catalog_path = Path(local_catalog_path) if local_catalog_path else None
        self.cache = SQLiteHydrationCache(cache_path, ttl_s=cache_ttl_s)
        self.rate_limiter = rate_limiter or HostRateLimiter(min_interval_s=min_interval_s)
        self._fetcher = fetcher or fetch_html_default

    def fetch_product_url(self, product_url: str, *, force_refresh: bool = False) -> list[PartOffer]:
        """Fetch seller rows for a single direct ISEE product URL (never crawls sitemaps)."""
        err = validate_isee_direct_product_url(product_url)
        if err:
            return [
                PartOffer(
                    source="isee",
                    status="unavailable",
                    fulfillment_mode="unknown",
                    url=product_url,
                    parser_warning=err,
                )
            ]

        if not force_refresh:
            cached = self.cache.get("isee", product_url)
            if cached is not None and isinstance(cached.get("offers"), list):
                out = [PartOffer.from_dict(item) for item in cached["offers"]]
                for o in out:
                    o.cached = True
                return out

        self.rate_limiter.wait_for_url(product_url)
        try:
            html_text = self._fetcher(product_url)
        except (OSError, ValueError, RuntimeError) as exc:
            return [
                PartOffer(
                    source="isee",
                    status="parser_unavailable",
                    fulfillment_mode="unknown",
                    url=product_url,
                    parser_warning=f"ISEE fetch failed: {type(exc).__name__}: {exc}",
                )
            ]

        offers = parse_isee_html(html_text, product_url)
        if not offers:
            return [
                PartOffer(
                    source="isee",
                    status="parser_unavailable",
                    fulfillment_mode="unknown",
                    url=product_url,
                    parser_warning="ISEE HTML canary: no seller-table__content rows parsed.",
                )
            ]
        self.cache.set("isee", product_url, {"offers": [o.to_dict() for o in offers]})
        return offers

    def search_local_catalog(self, query: str, *, limit: int = 20) -> list[PartOffer]:
        """Search an authorized local JSON/JSONL ISEE catalog snapshot without network calls."""
        if self.local_catalog_path is None or not self.local_catalog_path.is_file():
            return []
        q = normalize_persian_text(query).lower()
        if not q:
            return []
        raw_text = self.local_catalog_path.read_text(encoding="utf-8")
        if self.local_catalog_path.suffix.lower() == ".jsonl":
            items = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
        else:
            parsed = json.loads(raw_text)
            items = parsed if isinstance(parsed, list) else parsed.get("items", [])

        hits: list[PartOffer] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            hay = normalize_persian_text(
                f"{item.get('mpn', '')} {item.get('title', '')} {item.get('sku', '')}"
            ).lower()
            if q not in hay:
                continue
            cur = str(item.get("currency") or "").upper()
            price = _parse_number(item.get("unit_price") or item.get("price"))
            in_stock = bool(item.get("in_stock", False))
            breaks = (
                [PriceBreak(min_qty=1, unit_price=price, currency=cur)]
                if price is not None and cur
                else []
            )
            hits.append(
                PartOffer(
                    source="isee",
                    status="ok",
                    fulfillment_mode="iran_local_stock" if in_stock else "out_of_stock",
                    mpn=str(item.get("mpn") or item.get("title") or ""),
                    title=str(item.get("title") or item.get("mpn") or ""),
                    manufacturer=str(item.get("manufacturer") or ""),
                    package=str(item.get("package") or ""),
                    url=str(item.get("url") or ""),
                    sku=str(item.get("sku") or ""),
                    currency=cur,
                    stock_qty=int(item["stock_qty"]) if item.get("stock_qty") is not None else None,
                    in_stock=in_stock,
                    price_breaks=breaks,
                    moq=1 if breaks else None,
                    extra={"vendor": item.get("vendor"), "from_local_catalog": True},
                )
            )
            if len(hits) >= limit:
                break
        return hits
