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
