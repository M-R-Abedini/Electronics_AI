# SPDX-License-Identifier: Apache-2.0
"""Official global distributor adapters (DigiKey OAuth2 v4, Mouser api/v2, JLCPCB/LCSC, Nexar, OEMsecrets).

Retains complete commercial metadata on every normalized ``PartOffer``:
  - ``stock_qty``
  - ``price_breaks`` (with explicit ``currency``)
  - ``moq``
  - ``rohs``
  - ``lifecycle_status``
  - ``datasheet_url``
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..schema_guard import open_validated_catalog
from ._base import DEFAULT_USER_AGENT, PartOffer, PriceBreak

TransportFn = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]


def _default_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            return int(resp.status), dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        # Never echo request URL (which may carry Mouser apiKey in query string)
        return int(exc.code), dict(exc.headers), b""


def _parse_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    m = re.search(r"\d+", str(val).replace(",", ""))
    return int(m.group(0)) if m else None


def _parse_price(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    m = re.search(r"\d+(?:\.\d+)?", str(val).replace(",", ""))
    return float(m.group(0)) if m else None


def _currency_from_price_text(text: str, default: str = "USD") -> str:
    s = str(text or "")
    if "€" in s or "EUR" in s.upper():
        return "EUR"
    if "£" in s or "GBP" in s.upper():
        return "GBP"
    if "$" in s or "USD" in s.upper():
        return "USD"
    return default


class DigiKeyV4Adapter:
    """Official Digi-Key Product Information v4 client using OAuth2 client_credentials."""

    TOKEN_URL = "https://api.digikey.com/v1/oauth2/token"
    KEYWORD_URL = "https://api.digikey.com/products/v4/search/keyword"

    def __init__(
        self,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        transport: TransportFn | None = None,
        clock: Callable[[], float] = time.time,
        locale_site: str = "US",
        locale_currency: str = "USD",
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._transport = transport or _default_transport
        self._clock = clock
        self._locale_site = locale_site
        self._locale_currency = locale_currency
        self._cached_token: str | None = None
        self._token_expires_at: float = 0.0

    def _creds(self) -> tuple[str, str] | None:
        cid = self._client_id or os.getenv("DIGIKEY_CLIENT_ID", "").strip()
        csec = self._client_secret or os.getenv("DIGIKEY_CLIENT_SECRET", "").strip()
        if not cid or not csec:
            return None
        return cid, csec

    def _get_token(self, cid: str, csec: str) -> str | None:
        now = self._clock()
        if self._cached_token and now < self._token_expires_at - 30.0:
            return self._cached_token
        form = urllib.parse.urlencode({
            "client_id": cid,
            "client_secret": csec,
            "grant_type": "client_credentials",
        }).encode("ascii")
        status, _, raw = self._transport(
            "POST",
            self.TOKEN_URL,
            {
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": DEFAULT_USER_AGENT,
            },
            form,
        )
        if status != 200 or not raw:
            return None
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        token = str(payload.get("access_token") or "").strip()
        if not token:
            return None
        expires_in = float(payload.get("expires_in") or 600.0)
        self._cached_token = token
        self._token_expires_at = now + expires_in
        return token

    @staticmethod
    def normalize_product(product: dict[str, Any], *, currency: str = "USD") -> PartOffer | None:
        mpn = str(
            product.get("ManufacturerProductNumber")
            or product.get("ManufacturerPartNumber")
            or ""
        ).strip()
        if not mpn:
            return None
        mfr_obj = product.get("Manufacturer") or {}
        manufacturer = str(
            mfr_obj.get("Name") or mfr_obj.get("Value") or (mfr_obj if isinstance(mfr_obj, str) else "")
        ).strip()
        desc_obj = product.get("Description") or {}
        title = str(
            desc_obj.get("ProductDescription")
            or product.get("DetailedDescription")
            or mpn
        ).strip()
        stock_qty = _parse_int(product.get("QuantityAvailable"))

        # Variations carry StandardPricing & MinimumOrderQuantity in DigiKey v4
        price_breaks: list[PriceBreak] = []
        moq: int | None = None
        sku = ""
        variations = product.get("ProductVariations") or []
        if isinstance(variations, list) and variations:
            # Prefer Cut Tape / Digi-Reel / lowest MOQ variation
            ordered_vars = sorted(
                (v for v in variations if isinstance(v, dict)),
                key=lambda v: (_parse_int(v.get("MinimumOrderQuantity")) or 10**9),
            )
            chosen = ordered_vars[0] if ordered_vars else {}
            sku = str(chosen.get("DigiKeyProductNumber") or "")
            moq = _parse_int(chosen.get("MinimumOrderQuantity"))
            for tier in chosen.get("StandardPricing") or []:
                if not isinstance(tier, dict):
                    continue
                bq = _parse_int(tier.get("BreakQuantity"))
                up = _parse_price(tier.get("UnitPrice"))
                if bq and up is not None:
                    price_breaks.append(PriceBreak(min_qty=bq, unit_price=up, currency=currency))

        if not price_breaks and product.get("UnitPrice") is not None:
            up = _parse_price(product.get("UnitPrice"))
            if up is not None:
                price_breaks.append(PriceBreak(min_qty=moq or 1, unit_price=up, currency=currency))

        price_breaks.sort(key=lambda b: b.min_qty)
        classifications = product.get("Classifications") or {}
        rohs = str(classifications.get("RohsStatus") or product.get("RoHSStatus") or "").strip() or None
        status_obj = product.get("ProductStatus") or {}
        lifecycle = str(
            status_obj.get("Status")
            or (status_obj if isinstance(status_obj, str) else "")
            or product.get("ProductStatus")
            or ""
        ).strip() or None
        if product.get("Discontinued"):
            lifecycle = "Obsolete"
        elif product.get("EndOfLife"):
            lifecycle = "EndOfLife"

        in_stock = bool(stock_qty is not None and stock_qty > 0)
        return PartOffer(
            source="digikey",
            status="ok",
            fulfillment_mode="global_distributor" if in_stock else "out_of_stock",
            mpn=mpn,
            title=title,
            manufacturer=manufacturer,
            package=str(product.get("PackageType") or ""),
            url=str(product.get("ProductUrl") or ""),
            sku=sku or str(product.get("DigiKeyPartNumber") or ""),
            currency=currency,
            stock_qty=stock_qty,
            in_stock=in_stock,
            price_breaks=price_breaks,
            moq=moq or (price_breaks[0].min_qty if price_breaks else None),
            rohs=rohs,
            lifecycle_status=lifecycle,
            datasheet_url=str(product.get("DatasheetUrl") or product.get("PrimaryDatasheet") or "") or None,
            raw_availability="InStock" if in_stock else "OutOfStock",
        )

    def search(self, query: str, *, limit: int = 10) -> list[PartOffer]:
        creds = self._creds()
        if creds is None:
            return [
                PartOffer(
                    source="digikey",
                    status="unavailable",
                    fulfillment_mode="unknown",
                    parser_warning="Missing DIGIKEY_CLIENT_ID / DIGIKEY_CLIENT_SECRET.",
                )
            ]
        cid, csec = creds
        token = self._get_token(cid, csec)
        if not token:
            return [
                PartOffer(
                    source="digikey",
                    status="unavailable",
                    fulfillment_mode="unknown",
                    parser_warning="DigiKey OAuth2 client_credentials token exchange failed.",
                )
            ]
        body = json.dumps({"Keywords": str(query), "Limit": int(limit), "Offset": 0}).encode("utf-8")
        status, _, raw = self._transport(
            "POST",
            self.KEYWORD_URL,
            {
                "Authorization": f"Bearer {token}",
                "X-DIGIKEY-Client-Id": cid,
                "X-DIGIKEY-Locale-Site": self._locale_site,
                "X-DIGIKEY-Locale-Currency": self._locale_currency,
                "Content-Type": "application/json",
                "User-Agent": DEFAULT_USER_AGENT,
            },
            body,
        )
        if status != 200 or not raw:
            return [
                PartOffer(
                    source="digikey",
                    status="unavailable",
                    fulfillment_mode="unknown",
                    parser_warning=f"DigiKey v4 search returned HTTP {status}.",
                )
            ]
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        products = payload.get("Products") or payload.get("products") or []
        offers: list[PartOffer] = []
        for prod in products[:limit]:
            if isinstance(prod, dict):
                off = self.normalize_product(prod, currency=self._locale_currency)
                if off is not None:
                    offers.append(off)
        return offers


class MouserV2Adapter:
    """Official Mouser Search API v2 client retaining stock, price_breaks, MOQ, RoHS, lifecycle."""

    PARTNUMBER_URL = "https://api.mouser.com/api/v2/search/partnumber"
    KEYWORD_URL = "https://api.mouser.com/api/v2/search/keyword"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        transport: TransportFn | None = None,
    ) -> None:
        self._api_key = api_key
        self._transport = transport or _default_transport

    def _key(self) -> str:
        return (self._api_key or os.getenv("MOUSER_API_KEY", "")).strip()

    @staticmethod
    def normalize_part(part: dict[str, Any]) -> PartOffer | None:
        mpn = str(part.get("ManufacturerPartNumber") or "").strip()
        if not mpn:
            return None
        stock_qty = _parse_int(part.get("AvailabilityInStock"))
        if stock_qty is None:
            stock_qty = _parse_int(part.get("Availability"))
        moq = _parse_int(part.get("Min"))
        rohs = str(part.get("ROHSStatus") or "").strip() or None
        lifecycle = str(part.get("LifecycleStatus") or "").strip() or None
        price_breaks: list[PriceBreak] = []
        currency = "USD"
        for pb in part.get("PriceBreaks") or []:
            if not isinstance(pb, dict):
                continue
            bq = _parse_int(pb.get("Quantity"))
            up = _parse_price(pb.get("Price"))
            cur = str(pb.get("Currency") or _currency_from_price_text(str(pb.get("Price") or ""), "USD")).upper()
            if bq and up is not None:
                currency = cur
                price_breaks.append(PriceBreak(min_qty=bq, unit_price=up, currency=cur))
        price_breaks.sort(key=lambda b: b.min_qty)

        in_stock = bool(stock_qty is not None and stock_qty > 0)
        return PartOffer(
            source="mouser",
            status="ok",
            fulfillment_mode="global_distributor" if in_stock else "out_of_stock",
            mpn=mpn,
            title=str(part.get("Description") or mpn).strip(),
            manufacturer=str(part.get("Manufacturer") or "").strip(),
            package=str(part.get("Package") or ""),
            url=str(part.get("ProductDetailUrl") or ""),
            sku=str(part.get("MouserPartNumber") or ""),
            currency=currency,
            stock_qty=stock_qty,
            in_stock=in_stock,
            price_breaks=price_breaks,
            moq=moq or (price_breaks[0].min_qty if price_breaks else None),
            rohs=rohs,
            lifecycle_status=lifecycle,
            datasheet_url=str(part.get("DataSheetUrl") or "") or None,
            raw_availability=str(part.get("Availability") or ""),
        )

    def search(self, query: str, *, exact_partnumber: bool = True, limit: int = 10) -> list[PartOffer]:
        key = self._key()
        if not key:
            return [
                PartOffer(
                    source="mouser",
                    status="unavailable",
                    fulfillment_mode="unknown",
                    parser_warning="Missing MOUSER_API_KEY.",
                )
            ]
        if exact_partnumber:
            url = f"{self.PARTNUMBER_URL}?{urllib.parse.urlencode({'apiKey': key})}"
            body = json.dumps({
                "SearchByPartRequest": {"mouserPartNumber": str(query), "partSearchOptions": "Exact"}
            }).encode("utf-8")
        else:
            url = f"{self.KEYWORD_URL}?{urllib.parse.urlencode({'apiKey': key})}"
            body = json.dumps({
                "SearchByKeywordRequest": {"keyword": str(query), "records": int(limit), "startingRecord": 0}
            }).encode("utf-8")

        status, _, raw = self._transport(
            "POST",
            url,
            {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": DEFAULT_USER_AGENT},
            body,
        )
        if status != 200 or not raw:
            return [
                PartOffer(
                    source="mouser",
                    status="unavailable",
                    fulfillment_mode="unknown",
                    parser_warning=f"Mouser api/v2 returned HTTP {status}.",
                )
            ]
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        errors = payload.get("Errors") or []
        if isinstance(errors, list) and errors:
            msg = str(errors[0].get("Message") or errors[0].get("Code") or "Mouser API error")
            return [
                PartOffer(
                    source="mouser",
                    status="unavailable",
                    fulfillment_mode="unknown",
                    parser_warning=f"Mouser api/v2 error: {msg}",
                )
            ]
        parts = (payload.get("SearchResults") or {}).get("Parts") or []
        offers: list[PartOffer] = []
        for p in parts[:limit]:
            if isinstance(p, dict):
                off = self.normalize_part(p)
                if off is not None:
                    offers.append(off)
        return offers


class LcscLocalAdapter:
    """Offline JLCPCB/LCSC reader backed by schema-guarded vendored ``ComponentDatabase``."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else None
        self._db: Any | None = None

    def _open(self) -> Any | None:
        if self._db is not None:
            return self._db
        if self.db_path is None or not self.db_path.is_file():
            return None
        self._db = open_validated_catalog(self.db_path, "components")
        return self._db

    def lookup_mpn_or_lcsc(self, query: str, *, limit: int = 10) -> list[PartOffer]:
        db = self._open()
        if db is None:
            return []
        q = (query or "").strip()
        if not q:
            return []
        rows: list[dict[str, Any]] = []
        if re.fullmatch(r"C\d+", q, re.IGNORECASE):
            found = db.get_by_lcsc(q.upper())
            if found:
                rows.append(found)
        else:
            res = db.search(query=q, limit=limit)
            rows = list(res.get("results") or [])

        offers: list[PartOffer] = []
        for r in rows[:limit]:
            lcsc = str(r.get("lcsc") or "")
            price = _parse_price(r.get("price"))
            stock = _parse_int(r.get("stock"))
            breaks = [PriceBreak(min_qty=1, unit_price=price, currency="USD")] if price is not None else []
            in_stock = bool(stock is not None and stock > 0)
            offers.append(
                PartOffer(
                    source="lcsc",
                    status="ok",
                    fulfillment_mode="global_distributor" if in_stock else "out_of_stock",
                    mpn=str(r.get("mpn") or lcsc),
                    title=str(r.get("description") or r.get("mpn") or lcsc),
                    manufacturer=str(r.get("manufacturer") or ""),
                    package=str(r.get("package") or ""),
                    url=f"https://jlcpcb.com/partdetail/{lcsc}" if lcsc else "",
                    sku=lcsc,
                    currency="USD",
                    stock_qty=stock,
                    in_stock=in_stock,
                    price_breaks=breaks,
                    moq=1 if breaks else None,
                    lifecycle_status="Active" if in_stock else None,
                    extra={"library_type": r.get("library_type")},
                )
            )
        return offers
