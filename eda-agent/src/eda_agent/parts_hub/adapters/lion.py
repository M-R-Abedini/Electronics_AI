# SPDX-License-Identifier: Apache-2.0
"""Lazy live adapter for Lion Electronic (lionelectronic.ir).

Key engineering invariants:
1. Strips ``<template>...</template>`` blocks before parsing (never follows Lion's
   ``/__price_probe/`` decoy links).
2. Runs an explicit structural Canary check on ``product-order-box`` / ``product-stock`` /
   ``price-row`` markers; on HTML drift or WAF/challenge pages, fails closed to
   ``status="parser_unavailable"`` without throwing or fabricating prices.
3. Explicitly preserves Rial currency (``currency="IRR"``) — NEVER silently divides by 10
   or confuses Rial with Toman.
4. Enforces 6-hour SQLite hydration cache and ``>=2.1s/host`` rate limiting.
"""

from __future__ import annotations

import html as html_mod
import re
import urllib.parse
from collections.abc import Callable
from pathlib import Path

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

LION_HOST = "lionelectronic.ir"

_TEMPLATE_RE = re.compile(r"<template\b[^>]*>.*?</template>", re.IGNORECASE | re.DOTALL)
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.IGNORECASE | re.DOTALL)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_ORDER_BOX_RE = re.compile(r'class=["\'][^"\']*product-order-box[^"\']*["\']', re.IGNORECASE)
_STOCK_AMOUNT_RE = re.compile(
    r'<span[^>]+class=["\'][^"\']*stock-amount[^"\']*["\'][^>]*>\s*([^<]+?)\s*</span>',
    re.IGNORECASE,
)
_OUT_OF_STOCK_RE = re.compile(r"(?:ناموجود|اتمام\s*موجودی|out\s*of\s*stock)", re.IGNORECASE)
_PRICE_ROW_RE = re.compile(
    r'<div[^>]+class=["\'][^"\']*price-row[^"\']*["\'][^>]*>(.*?)</div>\s*</div>',
    re.IGNORECASE | re.DOTALL,
)
_ROW_QTY_RE = re.compile(
    r'(?:data-id=["\'](\d+)["\'][^>]*class=["\'][^"\']*pdct-quantity[^"\']*["\']|'
    r'class=["\'][^"\']*pdct-quantity[^"\']*["\'][^>]*>\s*([0-9۰-۹]+)\s*<)',
    re.IGNORECASE,
)
_NEW_PRICE_RE = re.compile(
    r'<span[^>]+class=["\'][^"\']*new-price[^"\']*["\'][^>]*>(.*?)</span>',
    re.IGNORECASE | re.DOTALL,
)
_WAF_MARKERS = (
    "cf-browser-verification",
    "just a moment...",
    "attention required! | cloudflare",
    "arvancloud",
    "ddos-guard",
    "captcha",
)
_LION_URL_ID_RE = re.compile(r"/products?/(\d+)-([^/?#]+)", re.IGNORECASE)


def _strip_tags(fragment: str) -> str:
    return normalize_persian_text(_TAG_RE.sub(" ", html_mod.unescape(fragment or "")))


def _parse_number(text: str) -> int | None:
    norm = normalize_persian_text(text)
    digits = re.sub(r"[^\d]", "", norm)
    return int(digits) if digits else None


def _detect_currency(price_text: str) -> str:
    norm = normalize_persian_text(price_text)
    if "ریال" in norm or "IRR" in norm.upper():
        return "IRR"
    if "تومان" in norm:
        return "TOMAN"
    return ""


def parse_lion_product_html(html_text: str, *, url: str = "") -> PartOffer:
    """Parse a Lion Electronic product page with fail-closed Canary validation."""
    raw = html_text or ""
    low = raw.lower()

    # 1. Fail-closed WAF / empty page detection
    if len(raw.strip()) < 100 or any(marker in low for marker in _WAF_MARKERS):
        return PartOffer(
            source="lion",
            status="parser_unavailable",
            fulfillment_mode="unknown",
            url=url,
            parser_warning="Lion HTML canary failed: empty body or WAF/challenge page detected.",
        )

    # 2. Strip <template> decoys and scripts before structural parsing
    cleaned = _TEMPLATE_RE.sub("", raw)
    cleaned = _SCRIPT_STYLE_RE.sub("", cleaned)

    # 3. Structural Canary check: Lion product pages must have product-order-box
    order_box_match = _ORDER_BOX_RE.search(cleaned)
    if order_box_match is None:
        return PartOffer(
            source="lion",
            status="parser_unavailable",
            fulfillment_mode="unknown",
            url=url,
            parser_warning="Lion HTML canary failed: missing 'product-order-box' structure.",
        )

    # Focus extraction on the order-box region (avoids related-product cards on the page)
    order_region = cleaned[order_box_match.start() : order_box_match.start() + 12000]

    # Title / MPN / SKU extraction
    sku = ""
    mpn = ""
    if url:
        m_id = _LION_URL_ID_RE.search(urllib.parse.urlsplit(url).path)
        if m_id:
            sku = m_id.group(1)
            mpn = urllib.parse.unquote(m_id.group(2)).strip()

    h1_m = _H1_RE.search(cleaned)
    title_m = _TITLE_RE.search(cleaned)
    title = _strip_tags(h1_m.group(1)) if h1_m else (_strip_tags(title_m.group(1)) if title_m else mpn)

    # Stock quantity
    stock_m = _STOCK_AMOUNT_RE.search(order_region)
    stock_qty: int | None = None
    if stock_m:
        stock_qty = _parse_number(stock_m.group(1))
    elif _OUT_OF_STOCK_RE.search(order_region):
        stock_qty = 0

    # Tiered price breaks (1 / 10 / 100 / ...)
    price_breaks: list[PriceBreak] = []
    detected_currencies: set[str] = set()

    # Split cleanly at each price-row block
    row_starts = [m.start() for m in re.finditer(r'<div[^>]+class=["\'][^"\']*price-row[^"\']*["\']', order_region, re.IGNORECASE)]
    for idx, st in enumerate(row_starts):
        en = row_starts[idx + 1] if idx + 1 < len(row_starts) else min(len(order_region), st + 1500)
        chunk = order_region[st:en]
        qm = _ROW_QTY_RE.search(chunk)
        pm = _NEW_PRICE_RE.search(chunk)
        if not qm or not pm:
            continue
        qty_str = qm.group(1) or qm.group(2) or ""
        qty_val = _parse_number(qty_str)
        price_str = _strip_tags(pm.group(1))
        price_val = _parse_number(price_str)
        cur = _detect_currency(price_str)
        if qty_val and price_val is not None and cur:
            detected_currencies.add(cur)
            price_breaks.append(PriceBreak(min_qty=qty_val, unit_price=float(price_val), currency=cur))

    # Deduplicate & sort price breaks by min_qty
    by_qty: dict[int, PriceBreak] = {}
    for pb in price_breaks:
        by_qty.setdefault(pb.min_qty, pb)
    sorted_breaks = [by_qty[k] for k in sorted(by_qty)]

    # Canary: if neither stock nor price breaks could be parsed inside product-order-box, fail closed!
    if stock_qty is None and not sorted_breaks:
        return PartOffer(
            source="lion",
            status="parser_unavailable",
            fulfillment_mode="unknown",
            mpn=mpn,
            title=title,
            url=url,
            sku=sku,
            parser_warning="Lion HTML canary failed: product-order-box contained no parsable stock or price rows.",
        )

    # Mixed currencies inside one product page is suspicious -> fail closed
    if len(detected_currencies) > 1:
        return PartOffer(
            source="lion",
            status="parser_unavailable",
            fulfillment_mode="unknown",
            mpn=mpn,
            title=title,
            url=url,
            sku=sku,
            parser_warning=f"Lion HTML canary failed: inconsistent currencies {sorted(detected_currencies)}.",
        )

    currency = next(iter(detected_currencies), "IRR" if sorted_breaks else "")
    in_stock = bool(stock_qty is not None and stock_qty > 0)
    fulfillment_mode = "iran_local_stock" if in_stock else "out_of_stock"

    return PartOffer(
        source="lion",
        status="ok",
        fulfillment_mode=fulfillment_mode,
        mpn=mpn,
        title=title,
        url=url,
        sku=sku,
        currency=currency,
        stock_qty=stock_qty,
        in_stock=in_stock,
        price_breaks=sorted_breaks,
        moq=sorted_breaks[0].min_qty if sorted_breaks else None,
        raw_availability="InStock" if in_stock else "OutOfStock",
        extra={"store_city": "Tehran", "currency_label": "Rial" if currency == "IRR" else currency},
    )


class LionAdapter:
    """Lazy live product hydrator for lionelectronic.ir with 6h SQLite cache & 2.1s/host limiter."""

    def __init__(
        self,
        *,
        cache_path: Path | str | None = None,
        cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
        min_interval_s: float = DEFAULT_HOST_MIN_INTERVAL_S,
        fetcher: Callable[[str], str] | None = None,
        rate_limiter: HostRateLimiter | None = None,
    ) -> None:
        self.cache = SQLiteHydrationCache(cache_path, ttl_s=cache_ttl_s)
        self.rate_limiter = rate_limiter or HostRateLimiter(min_interval_s=min_interval_s)
        self._fetcher = fetcher or fetch_html_default

    def fetch_offer(self, product_url: str, *, force_refresh: bool = False) -> PartOffer:
        """Hydrate a single Lion Electronic product URL (cached for 6 hours)."""
        url = (product_url or "").strip()
        parsed_url = urllib.parse.urlsplit(url)
        if not parsed_url.hostname or LION_HOST not in parsed_url.hostname.lower():
            return PartOffer(
                source="lion",
                status="unavailable",
                fulfillment_mode="unknown",
                url=url,
                parser_warning=f"Rejected non-Lion URL: {url!r}",
            )
        if "/__price_probe/" in parsed_url.path:
            return PartOffer(
                source="lion",
                status="unavailable",
                fulfillment_mode="unknown",
                url=url,
                parser_warning="Refused to fetch Lion anti-bot decoy path.",
            )

        if not force_refresh:
            cached_payload = self.cache.get("lion", url)
            if cached_payload is not None:
                offer = PartOffer.from_dict(cached_payload)
                offer.cached = True
                return offer

        self.rate_limiter.wait_for_url(url)
        try:
            html_text = self._fetcher(url)
        except (OSError, ValueError, RuntimeError) as exc:
            return PartOffer(
                source="lion",
                status="parser_unavailable",
                fulfillment_mode="unknown",
                url=url,
                parser_warning=f"Lion fetch failed: {type(exc).__name__}: {exc}",
            )

        offer = parse_lion_product_html(html_text, url=url)
        if offer.status == "ok":
            self.cache.set("lion", url, offer.to_dict())
        return offer
