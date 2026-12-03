# SPDX-License-Identifier: Apache-2.0
"""Lazy live adapter for Javan Electronic (javanelec.com).

Key engineering invariants:
1. Parses JSON-LD ``@type: "Product"`` (verified live against ``javanelec.com``) plus
   ``<meta name="availability">`` cross-check.
2. **HARD SEPARATION** between Tehran local stock and China import pre-order:
   - ``fulfillment_mode = "iran_local_stock"`` ONLY when ``priceCurrency == "IRR"`` AND
     availability is ``InStock`` (never ``PreOrder`` / ``OutOfStock``).
   - ``fulfillment_mode = "iran_import_preorder"`` whenever ``priceCurrency == "CNY"`` OR
     availability is ``PreOrder`` (keeps native ``CNY`` or ``IRR`` currency, NEVER silently
     converts currencies or leaks into Tehran local stock!).
   - ``fulfillment_mode = "out_of_stock"`` when ``OutOfStock`` and not ``PreOrder``.
3. Fails closed to ``status="parser_unavailable"`` when JSON-LD ``Product`` structure is
   missing or corrupted (WAF/HTML drift).
4. Enforces 6-hour SQLite cache and ``>=2.1s/host`` rate limiting.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from collections.abc import Callable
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

JAVAN_HOST = "javanelec.com"

_LD_JSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_META_AVAIL_RE = re.compile(
    r'<meta[^>]+name=["\']availability["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_PACKAGE_IN_DESC_RE = re.compile(r"پکیج\s*:\s*([^,\n،]+)", re.IGNORECASE)
_WAF_MARKERS = (
    "cf-browser-verification",
    "just a moment...",
    "attention required! | cloudflare",
    "arvancloud",
    "ddos-guard",
)


def _extract_product_ld_json(html_text: str) -> dict[str, Any] | None:
    """Locate the schema.org ``Product`` JSON-LD object in a Javan HTML page."""
    for match in _LD_JSON_RE.finditer(html_text or ""):
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        candidates = data if isinstance(data, list) else [data]
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            otype = obj.get("@type") or obj.get("type")
            if otype == "Product" or (isinstance(otype, list) and "Product" in otype):
                return obj
            graph = obj.get("@graph")
            if isinstance(graph, list):
                for node in graph:
                    if isinstance(node, dict) and (node.get("@type") == "Product"):
                        return node
    return None


def _norm_availability(raw: str) -> str:
    low = (raw or "").strip().lower()
    if "preorder" in low or "pre_order" in low:
        return "PreOrder"
    if "instock" in low or "in_stock" in low:
        return "InStock"
    if "outofstock" in low or "out_of_stock" in low:
        return "OutOfStock"
    return raw.strip()


def _parse_float(val: Any) -> float | None:
    if val is None:
        return None
    s = normalize_persian_text(str(val)).replace(",", "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_int(val: Any, default: int = 1) -> int:
    f = _parse_float(val)
    if f is None or f < 1:
        return default
    return round(f)


def parse_javan_product_html(html_text: str, *, url: str = "") -> PartOffer:
    """Parse Javan Electronic HTML/JSON-LD with hard local-stock vs import-preorder separation."""
    raw = html_text or ""
    low = raw.lower()
    if len(raw.strip()) < 100 or any(m in low for m in _WAF_MARKERS):
        return PartOffer(
            source="javan",
            status="parser_unavailable",
            fulfillment_mode="unknown",
            url=url,
            parser_warning="Javan HTML canary failed: empty body or WAF/challenge page detected.",
        )

    product = _extract_product_ld_json(raw)
    if product is None:
        return PartOffer(
            source="javan",
            status="parser_unavailable",
            fulfillment_mode="unknown",
            url=url,
            parser_warning="Javan HTML canary failed: missing schema.org Product JSON-LD block.",
        )

    raw_offers = product.get("offers")
    if isinstance(raw_offers, dict):
        offers_list = [raw_offers]
    elif isinstance(raw_offers, list):
        offers_list = [o for o in raw_offers if isinstance(o, dict)]
    else:
        offers_list = []

    if not offers_list:
        return PartOffer(
            source="javan",
            status="parser_unavailable",
            fulfillment_mode="unknown",
            mpn=str(product.get("mpn") or product.get("model") or ""),
            title=str(product.get("name") or ""),
            url=url or str(product.get("@id") or ""),
            sku=str(product.get("sku") or ""),
            parser_warning="Javan JSON-LD Product block contained no offers.",
        )

    meta_avail_m = _META_AVAIL_RE.search(raw)
    meta_avail = _norm_availability(meta_avail_m.group(1)) if meta_avail_m else ""

    # Separate offers strictly into local IRR InStock vs import/preorder vs out_of_stock
    local_breaks: list[PriceBreak] = []
    preorder_breaks: list[PriceBreak] = []
    other_breaks: list[PriceBreak] = []
    preorder_currency = ""
    other_currency = ""
    raw_avails: list[str] = []

    for off in offers_list:
        cur = str(off.get("priceCurrency") or "").strip().upper()
        avail = _norm_availability(str(off.get("availability") or ""))
        if avail:
            raw_avails.append(avail)
        price = _parse_float(off.get("price"))
        eq = off.get("eligibleQuantity")
        min_qty = _parse_int(eq.get("minValue") if isinstance(eq, dict) else 1, default=1)

        if cur == "CNY" or avail == "PreOrder":
            if not preorder_currency and cur:
                preorder_currency = cur
            if price is not None and cur:
                preorder_breaks.append(PriceBreak(min_qty=min_qty, unit_price=price, currency=cur))
        elif cur == "IRR" and avail == "InStock" and meta_avail != "OutOfStock":
            if price is not None:
                local_breaks.append(PriceBreak(min_qty=min_qty, unit_price=price, currency="IRR"))
        else:
            if not other_currency and cur:
                other_currency = cur
            if price is not None and cur:
                other_breaks.append(PriceBreak(min_qty=min_qty, unit_price=price, currency=cur))

    def _dedup_sort(breaks: list[PriceBreak]) -> list[PriceBreak]:
        by_q: dict[int, PriceBreak] = {}
        for b in breaks:
            by_q.setdefault(b.min_qty, b)
        return [by_q[q] for q in sorted(by_q)]

    # Determine canonical fulfillment mode (NEVER mix CNY/PreOrder into local_breaks!)
    if local_breaks:
        fulfillment_mode = "iran_local_stock"
        currency = "IRR"
        in_stock = True
        final_breaks = _dedup_sort(local_breaks)
        chosen_avail = "InStock"
    elif preorder_breaks or any(a == "PreOrder" for a in raw_avails):
        fulfillment_mode = "iran_import_preorder"
        currency = preorder_currency or (preorder_breaks[0].currency if preorder_breaks else "CNY")
        in_stock = False
        final_breaks = _dedup_sort(preorder_breaks)
        chosen_avail = "PreOrder"
    else:
        fulfillment_mode = "out_of_stock"
        currency = other_currency or (other_breaks[0].currency if other_breaks else "")
        in_stock = False
        final_breaks = _dedup_sort(other_breaks)
        chosen_avail = raw_avails[0] if raw_avails else (meta_avail or "OutOfStock")

    brand = product.get("brand")
    manufacturer = str(brand.get("name") if isinstance(brand, dict) else (brand or "")).strip()
    desc = str(product.get("description") or "")
    pkg_m = _PACKAGE_IN_DESC_RE.search(desc)
    package = normalize_persian_text(pkg_m.group(1)) if pkg_m else ""

    mpn = str(product.get("mpn") or product.get("model") or product.get("name") or "").strip()
    title = str(product.get("name") or mpn).strip()
    sku = str(product.get("sku") or "").strip()
    canonical_url = url or str(product.get("@id") or "")

    return PartOffer(
        source="javan",
        status="ok",
        fulfillment_mode=fulfillment_mode,
        mpn=mpn,
        title=title,
        manufacturer=manufacturer,
        package=package,
        url=canonical_url,
        sku=sku,
        currency=currency,
        stock_qty=None,  # Javan JSON-LD exposes availability status rather than exact count
        in_stock=in_stock,
        price_breaks=final_breaks,
        moq=final_breaks[0].min_qty if final_breaks else 1,
        raw_availability=chosen_avail,
        extra={
            "meta_availability": meta_avail or None,
            "is_tehran_local_stock": fulfillment_mode == "iran_local_stock",
            "is_china_import_preorder": fulfillment_mode == "iran_import_preorder",
            "has_local_and_preorder": bool(local_breaks and preorder_breaks),
        },
    )


class JavanAdapter:
    """Lazy live product hydrator for javanelec.com with 6h SQLite cache & 2.1s/host limiter."""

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
        """Hydrate a single Javan Electronic product URL (cached for 6 hours)."""
        url = (product_url or "").strip()
        parsed_url = urllib.parse.urlsplit(url)
        if not parsed_url.hostname or JAVAN_HOST not in parsed_url.hostname.lower():
            return PartOffer(
                source="javan",
                status="unavailable",
                fulfillment_mode="unknown",
                url=url,
                parser_warning=f"Rejected non-Javan URL: {url!r}",
            )

        if not force_refresh:
            cached_payload = self.cache.get("javan", url)
            if cached_payload is not None:
                offer = PartOffer.from_dict(cached_payload)
                offer.cached = True
                return offer

        self.rate_limiter.wait_for_url(url)
        try:
            html_text = self._fetcher(url)
        except (OSError, ValueError, RuntimeError) as exc:
            return PartOffer(
                source="javan",
                status="parser_unavailable",
                fulfillment_mode="unknown",
                url=url,
                parser_warning=f"Javan fetch failed: {type(exc).__name__}: {exc}",
            )

        offer = parse_javan_product_html(html_text, url=url)
        if offer.status == "ok":
            self.cache.set("javan", url, offer.to_dict())
        return offer
