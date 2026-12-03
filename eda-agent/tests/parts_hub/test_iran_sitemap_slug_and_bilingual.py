# SPDX-License-Identifier: Apache-2.0
"""Phase 3 Gate 2: <5s indexing for 57,685 Iranian slugs + bilingual Persian/English parametric parser."""

from __future__ import annotations

from pathlib import Path

from eda_agent.parts_hub import (
    IranSlugIndex,
    discover_javan_product_sitemaps,
    normalize_persian_text,
    parse_bilingual_query,
    translate_persian_to_english,
)


def test_persian_arabic_character_digit_and_zwnj_normalization():
    raw = "مقاومت\u200c ۱۰٬۰۰۰ كيلو اهم اس\u200cام\u200cدي ۰۶۰۳"
    norm = normalize_persian_text(raw)
    assert "ي" not in norm and "ك" not in norm
    assert "10,000" in norm and "0603" in norm
    assert "\u200c" not in norm


def test_bilingual_parser_feeds_vendored_smart_parser_accurately():
    r = parse_bilingual_query("مقاومت ۱۰ کیلو اهم اس ام دی ۰۶۰۳ ۱ درصد")
    assert r.persian_detected is True
    assert r.parsed.package == "0603"
    assert r.parsed.mounting_type == "SMD"
    specs = {sf.name: sf.value for sf in r.parsed.spec_filters}
    assert specs.get("Resistance") == "10kOhm"
    assert specs.get("Tolerance") == "1%"

    c = parse_bilingual_query("خازن سرامیکی ۱۰۰ نانو ۵۰ ولت 0603")
    assert c.parsed.package == "0603"
    cspecs = {sf.name: sf.value for sf in c.parsed.spec_filters}
    assert cspecs.get("Capacitance") == "100nF"
    assert cspecs.get("Voltage Rating") == "50V"

    ind = parse_bilingual_query("سلف 4.7 میکرو هانری 2 آمپر")
    ispecs = {sf.name: sf.value for sf in ind.parsed.spec_filters}
    assert ispecs.get("Inductance") == "4.7uH"
    assert ispecs.get("Current Rating") == "2A"

    ldo = parse_bilingual_query("رگولاتور AMS1117 3.3 ولت SOT-223")
    assert ldo.parsed.model_number == "AMS1117"
    assert ldo.parsed.package == "SOT-223"
    assert "AMS1117" in ldo.mpn_candidates

    # Shorthand unit translation check
    assert "22pF" in translate_persian_to_english("خازن ۲۲ پیکو ۵۰ ولت")
    assert "10uF" in translate_persian_to_english("خازن ۱۰ میکرو ۱۶ ولت")


def test_discover_dynamic_javan_product_sitemaps():
    idx_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://www.javanelec.com/sitemap/main_sitemap_aaaa.xml</loc></sitemap>
      <sitemap><loc>https://www.javanelec.com/sitemap/product_sitemap_0_3e8f3d89.xml</loc></sitemap>
      <sitemap><loc>https://www.javanelec.com/sitemap/product_sitemap_1_e29724db.xml</loc></sitemap>
    </sitemapindex>
    """
    subs = discover_javan_product_sitemaps(idx_xml)
    assert subs == [
        "https://www.javanelec.com/sitemap/product_sitemap_0_3e8f3d89.xml",
        "https://www.javanelec.com/sitemap/product_sitemap_1_e29724db.xml",
    ]


def test_index_57685_iran_slugs_under_5_seconds_and_bilingual_search(tmp_path: Path):
    """Hard Pass Gate: indexing 6,462 Lion + 51,223 Javan = 57,685 slugs MUST complete in < 5.0s."""
    lion_entries = [
        "<url><loc>https://lionelectronic.ir/products/39-BT151-500R</loc></url>",
        "<url><loc>https://lionelectronic.ir/products/2757-ESP32-S3-WROOM-1-N4</loc></url>",
        "<url><loc>https://lionelectronic.ir/products/812-AMS1117-3.3-SOT223</loc></url>",
    ]
    lion_entries.extend(
        f"<url><loc>https://lionelectronic.ir/products/{1000 + i}-IC-PART-{i:05d}</loc></url>"
        for i in range(6462 - len(lion_entries))
    )
    lion_xml = "<urlset>" + "".join(lion_entries) + "</urlset>"

    javan_seed = [
        "<url><loc>https://www.javanelec.com/shop/product/3963/non-brand/resistor-10kohms-0603-5%25-smd/مقاومت-10-کیلو-اهم-0603-smd</loc></url>",
        "<url><loc>https://www.javanelec.com/shop/product/20966/non-brand/resistor-10kohms-0603-1%25-smd/مقاومت-10-کیلو-اهم-1-درصد-0603-smd</loc></url>",
        "<url><loc>https://www.javanelec.com/shop/product/41619/yageo/capacitor-100nf-0603-x7r-50v-5%25-smd/خازن-100-نانو-فاراد-0603-50-ولت-smd</loc></url>",
    ]
    javan_0 = javan_seed + [
        f"<url><loc>https://www.javanelec.com/shop/product/{10000 + i}/yageo/resistor-{i}ohms-0805/مقاومت-{i}-اهم</loc></url>"
        for i in range(30000 - len(javan_seed))
    ]
    javan_1 = [
        f"<url><loc>https://www.javanelec.com/shop/product/{40000 + i}/vishay/diode-part-{i:05d}</loc></url>"
        for i in range(21223)
    ]
    javan_xml_0 = "<urlset>" + "".join(javan_0) + "</urlset>"
    javan_xml_1 = "<urlset>" + "".join(javan_1) + "</urlset>"

    index_xml = (
        "<sitemapindex>"
        "<sitemap><loc>https://www.javanelec.com/sitemap/product_sitemap_0_a.xml</loc></sitemap>"
        "<sitemap><loc>https://www.javanelec.com/sitemap/product_sitemap_1_b.xml</loc></sitemap>"
        "</sitemapindex>"
    )
    blobs = {
        "https://lionelectronic.ir/sitemap.xml": lion_xml,
        "https://javanelec.com/sitemap.xml": index_xml,
        "https://www.javanelec.com/sitemap/product_sitemap_0_a.xml": javan_xml_0,
        "https://www.javanelec.com/sitemap/product_sitemap_1_b.xml": javan_xml_1,
    }
    fetched_urls: list[str] = []

    def fake_fetch(url: str) -> str:
        fetched_urls.append(url)
        return blobs[url]

    idx = IranSlugIndex(tmp_path / "iran_slugs.db")
    stats = idx.refresh_from_sitemaps(fetcher=fake_fetch)

    # Verify ONLY the sitemap XMLs were fetched (zero product-page crawling!)
    assert len(fetched_urls) == 4  # Lion sitemap + Javan index + 2 Javan product sitemaps
    assert stats["lion_count"] == 6462
    assert stats["javan_count"] == 51223
    assert stats["total_count"] == 57685
    assert stats["total_build_seconds"] < 5.0, f"57,685-slug index exceeded 5s gate: {stats}"

    # Persian parametric queries hit exact slugs
    res_r = idx.search("مقاومت ۱۰ کیلو اهم 0603", limit=5)
    assert res_r and res_r[0].store == "javan" and "10kohms" in res_r[0].title_en

    res_c = idx.search("خازن ۱۰۰ نانو 0603 50 ولت", limit=5)
    assert res_c and res_c[0].store == "javan" and "100nf" in res_c[0].title_en

    # English MPN exact/prefix hits Lion cleanly
    res_esp = idx.search("ESP32-S3-WROOM-1-N4", limit=5)
    assert res_esp and res_esp[0].store == "lion" and res_esp[0].matched_by == "mpn_exact"

    # Non-ASCII Persian IRI URLs must percent-encode cleanly for stdlib urllib
    from eda_agent.parts_hub.adapters._base import encode_iri_url

    encoded = encode_iri_url(res_r[0].url)
    encoded.encode("ascii")
    assert "%D9%85%D9%82%D8%A7%D9%88%D9%85%D8%AA" in encoded


def test_bom_query_enrichment_and_strict_category_filtering(tmp_path: Path) -> None:
    """Enriched BOM queries normalize 4k7/2K4/330/0.1uF/5V1/GR and prevent cross-category false hits."""
    from eda_agent.parts_hub.bom_engine import BomLineInput, build_bom_search_query

    javan_xml = (
        "<urlset>"
        "<url><loc>https://www.javanelec.com/shop/product/1/yageo/resistor-330ohms-1206-5-smd/%D9%85%D9%82%D8%A7%D9%88%D9%85%D8%AA-330-%D8%A7%D9%87%D9%85-1206</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/2/yageo/resistor-4-7kohms-1206-5-smd/%D9%85%D9%82%D8%A7%D9%88%D9%85%D8%AA-4-7-%DA%A9%DB%8C%D9%84%D9%88-1206</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/3/yageo/resistor-2-4kohms-0805-1-smd</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/4/yageo/resistor-3-3kohms-1206-5-smd</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/5/yageo/resistor-3kohms-0805-5-smd</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/6/murata/capacitor-330nf-1206-x7r-50v-smd/%D8%AE%D8%A7%D8%B2%D9%86-330-%D9%86%D8%A7%D9%86%D9%88-1206</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/7/murata/capacitor-100nf-0603-x7r-50v-smd/%D8%AE%D8%A7%D8%B2%D9%86-100-%D9%86%D8%A7%D9%86%D9%88-0603</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/8/ti/opa355na-3k-soic-8</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/9/nxp/zener-5-1v-500mw/%D8%AF%DB%8C%D9%88%D8%AF-%D8%B2%D9%86%D8%B1-5-1-%D9%88%D9%84%D8%AA</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/10/kingbright/led-smd-0805-green</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/11/infineon/ir2111s</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/12/ti/ina126u</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/13/generic/fiber-washer-to-220</loc></url>"
        "<url><loc>https://www.javanelec.com/shop/product/14/generic/smt172-soic</loc></url>"
        "</urlset>"
    )
    idx = IranSlugIndex(tmp_path / "cat_test.db")
    idx.index_from_xml_blobs(javan_product_xmls=[javan_xml])

    # Bare "330" on R11 must match resistor 330ohms 1206, NEVER capacitor 330nf 1206!
    q, cat = build_bom_search_query(BomLineInput(["R11"], 4, value="330", package="Resistor_SMD:R_1206_3216Metric"))
    assert q == "resistor 330Ohm 1206" and cat == "resistor"
    hits = idx.search(q, expected_category=cat, strict_category=True)
    assert hits and "resistor 330ohms" in hits[0].title_en
    assert all("capacitor" not in h.title_en for h in hits)

    # European shorthand "4k7" and "2K4" match URL-split decimal slugs ("4 7kohms", "2 4kohms")
    q4k7, cat4k7 = build_bom_search_query(BomLineInput(["R15"], 4, value="4k7", package="Resistor_SMD:R_1206_3216Metric"))
    assert q4k7 == "resistor 4.7kOhm 1206"
    h4k7 = idx.search(q4k7, expected_category=cat4k7, strict_category=True)
    assert h4k7 and "4 7kohms" in h4k7[0].title_en

    q2k4, cat2k4 = build_bom_search_query(BomLineInput(["R22"], 1, value="2K4", package="Resistor_SMD:R_1206_3216Metric"))
    h2k4 = idx.search(q2k4, expected_category=cat2k4, strict_category=True)
    assert h2k4 and "2 4kohms" in h2k4[0].title_en

    # Exact "3k" resistor must outrank "3.3k" ("3 3kohms") AND never match opamp "opa355na 3k"
    q3k, cat3k = build_bom_search_query(BomLineInput(["R3"], 2, value="3k", package="Resistor_SMD:R_1206_3216Metric"))
    h3k = idx.search(q3k, expected_category=cat3k, strict_category=True)
    assert h3k and "resistor 3kohms" in h3k[0].title_en
    assert all("opa355" not in h.title_en for h in h3k)

    # "0.1uF/25V" normalizes to 100nF capacitor
    qc, catc = build_bom_search_query(BomLineInput(["C1"], 3, value="0.1uF/25V", package="Capacitor_SMD:C_0603_1608Metric"))
    assert qc == "capacitor 100nF 0603" and catc == "capacitor"
    hc = idx.search(qc, expected_category=catc, strict_category=True)
    assert hc and "capacitor 100nf 0603" in hc[0].title_en

    # "5V1" zener & "GR" LED color expansion
    qz, catz = build_bom_search_query(BomLineInput(["D1"], 3, value="5V1", package="Diode_SMD:D_SOD-123"))
    hz = idx.search(qz, expected_category=catz, strict_category=True)
    assert hz and "zener 5 1v" in hz[0].title_en

    ql, catl = build_bom_search_query(BomLineInput(["D7"], 1, value="GR", package="LED_SMD:LED_0805_2012Metric"))
    assert ql == "LED green 0805" and catl == "led"
    hl = idx.search(ql, expected_category=catl, strict_category=True)
    assert hl and "led smd 0805 green" in hl[0].title_en

    # Packaging/grade suffix fallback hits IR2111S & INA126U cleanly
    q_ir, cat_ir = build_bom_search_query(BomLineInput(["IC1"], 1, mpn="IR2111STRPBF", value="IR2111STRPBF", package="Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"))
    h_ir = idx.search(q_ir, expected_category=cat_ir)
    assert h_ir and h_ir[0].title_en == "ir2111s"

    q_ina, cat_ina = build_bom_search_query(BomLineInput(["U3"], 1, mpn="INA126UA", value="INA126UA", package="Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"))
    h_ina = idx.search(q_ina, expected_category=cat_ina)
    assert h_ina and h_ina[0].title_en == "ina126u"

    # Unstocked specialized MPNs must return NO_HIT (never fall back to bare package tokens like TO-220 / SOIC!)
    q_mos, _ = build_bom_search_query(BomLineInput(["Q1"], 1, mpn="IPP023N10N5", value="IPP023N10N5", package="Heizmoebel8:TO-220-3_Edge_HS1"))
    assert idx.search(q_mos) == []
    q_u1, _ = build_bom_search_query(BomLineInput(["U1"], 2, mpn="INA241A3IDR", value="INA241A3IDR", package="Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"))
    assert idx.search(q_u1) == []
