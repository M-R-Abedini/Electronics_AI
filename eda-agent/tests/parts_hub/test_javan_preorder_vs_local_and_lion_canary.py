# SPDX-License-Identifier: Apache-2.0
"""Phase 3 Gate 3: Javan CNY PreOrder vs IRR Local Stock, Lion Canary fail-closed, land.py & dual-currency BOM."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from eda_agent.parts_hub import (
    BomLineInput,
    HostRateLimiter,
    IseeAdapter,
    JavanAdapter,
    LionAdapter,
    PartOffer,
    PartsHub,
    PriceBreak,
    evaluate_land_compatibility,
    evaluate_substitute,
    parse_bom_csv,
    parse_javan_product_html,
    parse_lion_product_html,
)

LION_REAL_LIKE_HTML = """<!doctype html>
<html>
<head><title>لیون الکترونیک - BT151-500R</title></head>
<body>
<h1>BT151-500R</h1>
<div class="product-order-box">
  <div class="product-box">
    <div class="product-stock">
      <span class="stock-amount">746</span>
      <span class="stock-label">موجودی محصول</span>
    </div>
    <div class="price-row">
      <div class="price-qty">تعداد</div>
      <div class="price-text">قیمت</div>
    </div>
    <div class="price-row">
      <div class="price-qty"><a href="javascript:void(0)" data-id="1" class="pdct-quantity">1</a></div>
      <div class="price-text" data-tier-price-source="/__price_probe/view/39/deadbeef">
        <template data-lion-price-decoy="1"><a rel="nofollow" href="/__price_probe/view/39/deadbeef">tier pricing feed</a></template>
        <span class="price-group"><span class="new-price"> 705,600 ریال </span></span>
      </div>
    </div>
    <div class="price-row">
      <div class="price-qty"><a href="javascript:void(0)" data-id="10" class="pdct-quantity">10</a></div>
      <div class="price-text"><span class="price-group"><span class="new-price"> 685,440 ریال </span></span></div>
    </div>
    <div class="price-row">
      <div class="price-qty"><a href="javascript:void(0)" data-id="100" class="pdct-quantity">100</a></div>
      <div class="price-text"><span class="price-group"><span class="new-price"> 670,320 ریال </span></span></div>
    </div>
  </div>
</div>
</body></html>
"""

JAVAN_LOCAL_IRR_HTML = """<!doctype html>
<html><head>
<meta name="availability" content="instock">
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "Product",
  "@id": "https://www.javanelec.com/shop/product/3963/non-brand/resistor-10kohms-0603-5%25-smd",
  "name": "RESISTOR 10KOHMS 0603 5% SMD",
  "mpn": "RC0603JR-0710KL",
  "sku": "3963",
  "brand": {"name": "Yageo"},
  "description": "برند: Yageo, پکیج: 0603, Resistance: 10kΩ",
  "offers": [
    {"@type":"Offer","price":"2540","priceCurrency":"IRR","availability":"https://schema.org/InStock","eligibleQuantity":{"@type":"QuantitativeValue","minValue":"1","maxValue":"999"}},
    {"@type":"Offer","price":"2410","priceCurrency":"IRR","availability":"https://schema.org/InStock","eligibleQuantity":{"@type":"QuantitativeValue","minValue":"1000","maxValue":"4999"}},
    {"@type":"Offer","price":"2280","priceCurrency":"IRR","availability":"https://schema.org/InStock","eligibleQuantity":{"@type":"QuantitativeValue","minValue":"5000"}}
  ]
}
</script>
</head><body><div>موجود در انبار</div></body></html>
"""

JAVAN_PREORDER_CNY_HTML = """<!doctype html>
<html><head>
<meta name="availability" content="outofstock">
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "Product",
  "@id": "https://www.javanelec.com/shop/product/31550/vishay/byw56",
  "name": "BYW56",
  "mpn": "BYW56",
  "sku": "31550",
  "brand": {"name": "Vishay"},
  "description": "برند: Vishay, پکیج: SOD-57",
  "offers": [
    {"@type":"Offer","price":"2.6","priceCurrency":"CNY","availability":"https://schema.org/PreOrder","eligibleQuantity":{"@type":"QuantitativeValue","minValue":"1"}}
  ]
}
</script>
</head><body></body></html>
"""

JAVAN_PREORDER_IRR_HTML = """<!doctype html>
<html><head>
<meta name="availability" content="outofstock">
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "Product",
  "@id": "https://www.javanelec.com/shop/product/10273/ams/ams1117-1-8",
  "name": "AMS1117-1.8",
  "mpn": "AMS1117-1.8",
  "sku": "10273",
  "offers": [
    {"@type":"Offer","price":"86400","priceCurrency":"IRR","availability":"https://schema.org/PreOrder","eligibleQuantity":{"@type":"QuantitativeValue","minValue":"1"}}
  ]
}
</script>
</head><body></body></html>
"""


def test_javan_hard_separation_local_irr_vs_import_preorder_cny():
    local = parse_javan_product_html(
        JAVAN_LOCAL_IRR_HTML,
        url="https://www.javanelec.com/shop/product/3963/non-brand/resistor-10kohms-0603-5%25-smd",
    )
    assert local.status == "ok"
    assert local.fulfillment_mode == "iran_local_stock"
    assert local.currency == "IRR"
    assert local.in_stock is True
    assert local.package == "0603"
    assert local.unit_price_for_qty(1) == pytest.approx(2540.0)
    assert local.unit_price_for_qty(1000) == pytest.approx(2410.0)
    assert local.unit_price_for_qty(5000) == pytest.approx(2280.0)

    cny_pre = parse_javan_product_html(
        JAVAN_PREORDER_CNY_HTML,
        url="https://www.javanelec.com/shop/product/31550/vishay/byw56",
    )
    assert cny_pre.status == "ok"
    assert cny_pre.fulfillment_mode == "iran_import_preorder"
    assert cny_pre.currency == "CNY"
    assert cny_pre.in_stock is False
    assert cny_pre.unit_price_for_qty(1) == pytest.approx(2.6)
    assert cny_pre.extra["is_tehran_local_stock"] is False
    assert cny_pre.extra["is_china_import_preorder"] is True

    # Even an IRR-priced PreOrder MUST NOT be misclassified as Tehran local stock!
    irr_pre = parse_javan_product_html(
        JAVAN_PREORDER_IRR_HTML,
        url="https://www.javanelec.com/shop/product/10273/ams/ams1117-1-8",
    )
    assert irr_pre.status == "ok"
    assert irr_pre.fulfillment_mode == "iran_import_preorder"
    assert irr_pre.in_stock is False

    # Missing JSON-LD -> fail closed
    broken = parse_javan_product_html("<html><body>Site redesigned</body></html>", url="https://www.javanelec.com/shop/product/1/x/y")
    assert broken.status == "parser_unavailable"


def test_lion_parser_irr_tiers_decoy_safety_and_canary_fail_closed(tmp_path: Path):
    offer = parse_lion_product_html(
        LION_REAL_LIKE_HTML,
        url="https://lionelectronic.ir/products/39-BT151-500R",
    )
    assert offer.status == "ok"
    assert offer.fulfillment_mode == "iran_local_stock"
    assert offer.currency == "IRR"  # Rial, NEVER silently divided by 10!
    assert offer.stock_qty == 746
    assert offer.in_stock is True
    assert [(b.min_qty, b.unit_price, b.currency) for b in offer.price_breaks] == [
        (1, 705600.0, "IRR"),
        (10, 685440.0, "IRR"),
        (100, 670320.0, "IRR"),
    ]
    assert offer.unit_price_for_qty(10) == pytest.approx(685440.0)

    # Canary fail-closed on HTML redesign / WAF challenge
    redesigned = parse_lion_product_html(
        "<html><body><div class='new-react-root'>Changed DOM</div></body></html>",
        url="https://lionelectronic.ir/products/39-BT151-500R",
    )
    assert redesigned.status == "parser_unavailable"
    assert redesigned.price_breaks == []

    waf = parse_lion_product_html(
        "<html><head><title>Just a moment...</title></head><body class='cf-browser-verification'>Wait</body></html>",
        url="https://lionelectronic.ir/products/39-BT151-500R",
    )
    assert waf.status == "parser_unavailable"

    # Adapter refuses decoy probe path, enforces >=2.1s host rate limiter & 6-hour SQLite cache
    sleeps: list[float] = []
    now = [100.0]

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    limiter = HostRateLimiter(min_interval_s=2.1, clock=lambda: now[0], sleeper=fake_sleep)
    fetches = []

    def fake_fetch(url: str) -> str:
        fetches.append(url)
        return LION_REAL_LIKE_HTML

    adapter = LionAdapter(cache_path=tmp_path / "cache.db", rate_limiter=limiter, fetcher=fake_fetch)
    decoy_res = adapter.fetch_offer("https://lionelectronic.ir/__price_probe/view/39/deadbeef")
    assert decoy_res.status == "unavailable" and not fetches

    first = adapter.fetch_offer("https://lionelectronic.ir/products/39-BT151-500R")
    assert first.status == "ok" and first.cached is False
    second = adapter.fetch_offer("https://lionelectronic.ir/products/39-BT151-500R")
    assert second.status == "ok" and second.cached is True
    assert len(fetches) == 1  # Served from 6-hour SQLite cache!

    # Second uncached URL triggers >= 2.1s polite host spacing
    adapter.fetch_offer("https://lionelectronic.ir/products/40-BT152-600R")
    assert len(fetches) == 2 and sleeps and sleeps[0] >= 2.1


def test_isee_rejects_crawl_urls_and_supports_authorized_local_catalog(tmp_path: Path):
    catalog = tmp_path / "isee_local.json"
    catalog.write_text(
        json.dumps([
            {
                "mpn": "AMS1117-3.3",
                "title": "AMS1117-3.3 SOT-223",
                "currency": "TOMAN",
                "unit_price": 12000,
                "in_stock": True,
                "vendor": "TehranIC",
            }
        ]),
        encoding="utf-8",
    )
    isee = IseeAdapter(local_catalog_path=catalog)
    blocked = isee.fetch_product_url("https://isee.sisoog.com/sitemap.xml")
    assert blocked[0].status == "unavailable" and "prohibited" in (blocked[0].parser_warning or "")

    hits = isee.search_local_catalog("AMS1117")
    assert len(hits) == 1
    assert hits[0].currency == "TOMAN" and hits[0].fulfillment_mode == "iran_local_stock"


def test_alternatives_and_land_compatibility_tag_footprint_land_only():
    # Identical 2-pad SMD footprint -> fits with explicit pin_compatibility="footprint_land_only"!
    orig_pads = [
        {"number": "1", "x": -0.8, "y": 0.0, "hole": False},
        {"number": "2", "x": 0.8, "y": 0.0, "hole": False},
    ]
    swapped_pads = [
        {"number": "2", "x": -0.8, "y": 0.0, "hole": False},
        {"number": "1", "x": 0.8, "y": 0.0, "hole": False},
    ]
    land_ok = evaluate_land_compatibility(orig_pads, orig_pads)
    assert land_ok["checked"] is True and land_ok["fits"] is True
    assert land_ok["pin_compatibility"] == "footprint_land_only"

    # Swapped pad 1/2 rotated 180 deg caught by land.py!
    land_swap = evaluate_land_compatibility(orig_pads, swapped_pads)
    assert land_swap["pin_compatibility"] == "footprint_land_only"
    assert land_swap["turn_deg"] == 180 or bool(land_swap["renumbered"])

    # Combine vendored alternatives.py (121 rules) + land.py
    orig_part = {
        "mpn": "RC0603FR-0710KL",
        "package": "0603",
        "subcategory": "Chip Resistor - Surface Mount",
        "specs": {"Resistance": "10kΩ", "Tolerance": "±1%", "Power(Watts)": "100mW", "Package": "0603"},
    }
    cand_good = {
        "mpn": "ERJ-3EKF1002V",
        "package": "0603",
        "subcategory": "Chip Resistor - Surface Mount",
        "specs": {"Resistance": "10kΩ", "Tolerance": "±1%", "Power(Watts)": "100mW", "Package": "0603"},
    }
    sub = evaluate_substitute(orig_part, cand_good, original_pads=orig_pads, candidate_pads=orig_pads)
    assert sub.compatible is True
    assert sub.pin_compatibility == "footprint_land_only"
    assert sub.land_report is not None and sub.land_report["fits"] is True


def test_dual_currency_bom_costing_no_10x_error_and_canary_resilience(tmp_path: Path):
    """Verify IRR/TOMAN exactness, CNY PreOrder isolation, USD separation, and Canary fail-closed survival."""
    bom_csv = """Designator,Quantity,MPN,Value,Footprint,LCSC
R1;R2;R3;R4;R5;R6;R7;R8;R9;R10,10,RC0603JR-0710KL,10k,0603,C25804
Q1;Q2,2,BT151-500R,BT151-500R,TO-220,C11111
D1,1,BYW56,BYW56,SOD-57,C22222
U1,1,AMS1117-3.3,AMS1117-3.3,SOT-223,C6186
U2,1,BROKEN-CANARY-IC,BROKEN,QFN-32,
"""
    items = parse_bom_csv(bom_csv)
    assert len(items) == 5

    # Inject Lion (real HTML for Q1/Q2, broken Canary HTML for U2), Javan (local IRR for R1..R10, CNY PreOrder for D1)
    html_map = {
        "https://www.javanelec.com/shop/product/3963/non-brand/resistor-10kohms-0603-5%25-smd": JAVAN_LOCAL_IRR_HTML,
        "https://lionelectronic.ir/products/39-BT151-500R": LION_REAL_LIKE_HTML,
        "https://www.javanelec.com/shop/product/31550/vishay/byw56": JAVAN_PREORDER_CNY_HTML,
        "https://lionelectronic.ir/products/999-BROKEN-CANARY-IC": "<html><body>WAF challenge</body></html>",
    }
    items[0].iran_urls = ["https://www.javanelec.com/shop/product/3963/non-brand/resistor-10kohms-0603-5%25-smd"]
    items[1].iran_urls = ["https://lionelectronic.ir/products/39-BT151-500R"]
    items[2].iran_urls = ["https://www.javanelec.com/shop/product/31550/vishay/byw56"]
    items[4].iran_urls = ["https://lionelectronic.ir/products/999-BROKEN-CANARY-IC"]

    isee_cat = tmp_path / "isee_local.json"
    isee_cat.write_text(
        json.dumps([
            {"mpn": "AMS1117-3.3", "title": "AMS1117-3.3", "currency": "TOMAN", "unit_price": 12000, "in_stock": True}
        ]),
        encoding="utf-8",
    )

    hub = PartsHub(
        lion=LionAdapter(min_interval_s=0.0, fetcher=lambda u: html_map[u]),
        javan=JavanAdapter(min_interval_s=0.0, fetcher=lambda u: html_map[u]),
        isee=IseeAdapter(local_catalog_path=isee_cat),
    )

    global_prices = {
        "RC0603JR-0710KL": 0.002,
        "BT151-500R": 0.45,
        "BYW56": 0.18,
        "AMS1117-3.3": 0.08,
    }

    def fake_global(line: BomLineInput, req_qty: int) -> list[PartOffer]:
        p = global_prices.get(line.mpn)
        if p is None:
            return []
        return [
            PartOffer(
                source="lcsc",
                status="ok",
                fulfillment_mode="global_distributor",
                mpn=line.mpn,
                sku=line.lcsc,
                currency="USD",
                stock_qty=5000,
                in_stock=True,
                price_breaks=[PriceBreak(min_qty=1, unit_price=p, currency="USD")],
            )
        ]

    audit = hub.audit_bom_dual_currency(items, board_qty=1, global_offer_resolver=fake_global)

    # Exact IRR math (ZERO 10x error!):
    #   R1..R10 (10x @ 2,540 IRR from Javan Tehran InStock) = 25,400 IRR
    #   Q1..Q2  (2x  @ 705,600 IRR from Lion Tehran InStock) = 1,411,200 IRR
    #   U1      (1x  @ 12,000 TOMAN from ISEE -> explicit 10x = 120,000 IRR)
    #   D1      (1x  @ 2.6 CNY from Javan PreOrder -> MUST NOT enter IRR total!)
    #   U2      (Lion Canary fail-closed -> recorded in parser_warnings, audit survives!)
    expected_irr = 25400.0 + 1411200.0 + 120000.0
    assert audit["totals"]["iran_local_irr"] == pytest.approx(expected_irr)
    assert audit["totals"]["iran_local_toman_equiv"] == pytest.approx(expected_irr / 10.0)
    assert audit["totals"]["iran_import_preorder_cny"] == pytest.approx(2.6)
    expected_usd = 10 * 0.002 + 2 * 0.45 + 1 * 0.18 + 1 * 0.08
    assert audit["totals"]["global_usd"] == pytest.approx(expected_usd)
    assert audit["totals"]["combined_with_fx"] is None  # Never invent FX rates!
    assert audit["coverage"]["iran_local_stock_lines"] == 3
    assert audit["coverage"]["iran_import_preorder_only_lines"] == 1
    assert audit["coverage"]["global_usd_lines"] == 4
    assert len(audit["parser_warnings"]) == 1 and "lion" in audit["parser_warnings"][0].lower()

    # Now re-run with explicit user-supplied FX rates
    audit_fx = hub.audit_bom_dual_currency(
        items,
        board_qty=1,
        fx_rates={"USD_TO_IRR": 800000.0, "CNY_TO_IRR": 110000.0},
        global_offer_resolver=fake_global,
    )
    assert audit_fx["totals"]["combined_with_fx"]["global_usd_in_irr"] == pytest.approx(expected_usd * 800000.0)
    assert audit_fx["totals"]["combined_with_fx"]["iran_preorder_cny_in_irr"] == pytest.approx(2.6 * 110000.0)
