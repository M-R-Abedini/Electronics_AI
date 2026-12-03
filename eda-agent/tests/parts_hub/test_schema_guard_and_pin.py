# SPDX-License-Identifier: Apache-2.0
"""Phase 3 Gate 1: Pinned pcbparts-mcp SHA integrity, SQLite schema guard, data-only refresh & global APIs."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from eda_agent.parts_hub import (
    PINNED_UPSTREAM_REPO,
    PINNED_UPSTREAM_SHA,
    DataRefreshSecurityError,
    DigiKeyV4Adapter,
    MouserV2Adapter,
    SchemaMismatchError,
    open_validated_catalog,
    refresh_data_only,
    validate_catalog_db,
    verify_upstream_pin,
)
from eda_agent.parts_hub._upstream import alternatives as upstream_alternatives
from eda_agent.parts_hub.schema_guard import UPSTREAM_DIR


def test_upstream_pin_verified_and_excludes_pdfs_and_samacsys():
    res = verify_upstream_pin()
    assert res.ok is True, f"Pin verification failed: {res}"
    assert res.repo == PINNED_UPSTREAM_REPO
    assert res.commit_sha == PINNED_UPSTREAM_SHA
    assert len(res.commit_sha) == 40
    assert res.verified_files == 47
    assert res.mismatched_files == []
    assert res.missing_files == []
    assert res.unexpected_files == []
    assert res.forbidden_hits == []
    # 121 engineering substitution compatibility rules from pinned pcbparts-mcp
    assert len(upstream_alternatives.COMPATIBILITY_RULES) == 121

    # Explicitly assert zero PDFs or SamacSys modules exist under parts_hub/
    hub_root = UPSTREAM_DIR.parent
    for path in hub_root.rglob("*"):
        if not path.is_file():
            continue
        low = path.as_posix().lower()
        assert not low.endswith(".pdf"), f"Unexpected PDF in parts_hub: {path}"
        assert "rules_sources" not in low
        assert path.name.lower() not in {"cse.py", "cse_store.py", "cse_archive.py"}


def test_upstream_pin_detects_tampering(tmp_path: Path):
    fake_up = tmp_path / "_upstream"
    fake_up.mkdir()
    sample = fake_up / "land.py"
    sample.write_text("x = 1\n", encoding="utf-8")
    manifest = {
        "repo": PINNED_UPSTREAM_REPO,
        "commit_sha": PINNED_UPSTREAM_SHA,
        "files": {"land.py": "0" * 64},
    }
    (fake_up / "PINNED_UPSTREAM.json").write_text(json.dumps(manifest), encoding="utf-8")

    res = verify_upstream_pin(fake_up)
    assert res.ok is False
    assert "land.py" in res.mismatched_files


def _build_minimal_db(path: Path, kind: str, *, drop_column: str | None = None) -> None:
    conn = sqlite3.connect(str(path))
    try:
        if kind == "components":
            cols = [
                "lcsc TEXT PRIMARY KEY",
                "mpn TEXT",
                "manufacturer TEXT",
                "package TEXT",
                "stock INTEGER",
                "library_type TEXT",
                "subcategory_id INTEGER",
                "price REAL",
                "description TEXT",
                "attributes TEXT",
            ]
            if drop_column:
                cols = [c for c in cols if not c.startswith(drop_column + " ")]
            conn.executescript(
                f"""
                CREATE TABLE components ({', '.join(cols)});
                CREATE TABLE subcategories (id INTEGER PRIMARY KEY, name TEXT, category_id INTEGER, category_name TEXT);
                CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT, slug TEXT);
                CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT);
                CREATE VIRTUAL TABLE components_fts USING fts5(lcsc, mpn, manufacturer, description);
                INSERT INTO subcategories VALUES (1, 'Chip Resistor', 1, 'Resistors');
                INSERT INTO categories VALUES (1, 'Resistors', 'resistors');
                INSERT INTO metadata VALUES ('scraped_at', '2026-12-02T00:00:00+00:00');
                """
            )
            if not drop_column:
                conn.execute(
                    "INSERT INTO components VALUES ('C25804','0603WAF1002T5E','UNI-ROYAL','0603',50000,'b',1,0.0018,'10k 1% 0603','{}')"
                )
        elif kind == "boards":
            conn.executescript(
                """
                CREATE TABLE boards (id INTEGER PRIMARY KEY, slug TEXT, name TEXT, layers INTEGER, component_count INTEGER, net_count INTEGER, key_ics_text TEXT);
                CREATE TABLE board_tags (board_id INTEGER, tag TEXT);
                CREATE TABLE board_key_ics (board_id INTEGER, ic TEXT);
                CREATE TABLE board_components (id INTEGER PRIMARY KEY, board_id INTEGER, ref TEXT, value TEXT, footprint TEXT, mpn TEXT, lcsc TEXT);
                """
            )
        elif kind == "sensor":
            conn.executescript(
                """
                CREATE TABLE sensors (id TEXT PRIMARY KEY, name TEXT, manufacturer TEXT, type TEXT, voltage TEXT, description TEXT);
                CREATE TABLE sensor_measures (sensor_id TEXT, measure TEXT);
                CREATE TABLE sensor_protocols (sensor_id TEXT, protocol TEXT);
                CREATE TABLE sensor_platforms (sensor_id TEXT, platform TEXT);
                CREATE TABLE sensor_urls (sensor_id TEXT, url TEXT);
                CREATE VIRTUAL TABLE sensors_fts USING fts5(id, name, manufacturer, description);
                """
            )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["components", "boards", "sensor"])
def test_schema_guard_validates_all_three_catalog_kinds(tmp_path: Path, kind: str):
    db_path = tmp_path / f"{kind}.db"
    _build_minimal_db(db_path, kind)
    summary = validate_catalog_db(db_path, kind)
    assert summary["ok"] is True
    assert summary["kind"] == kind

    reader = open_validated_catalog(db_path, kind)
    assert reader is not None
    if hasattr(reader, "close"):
        reader.close()


def test_schema_guard_fails_loudly_on_column_or_table_drift(tmp_path: Path):
    bad_col_db = tmp_path / "drifted_components.db"
    _build_minimal_db(bad_col_db, "components", drop_column="library_type")
    with pytest.raises(SchemaMismatchError) as excinfo:
        validate_catalog_db(bad_col_db, "components")
    assert "library_type" in excinfo.value.missing_columns["components"]

    empty_db = tmp_path / "empty.db"
    sqlite3.connect(str(empty_db)).close()
    with pytest.raises(SchemaMismatchError) as excinfo2:
        validate_catalog_db(empty_db, "boards")
    assert "boards" in excinfo2.value.missing_tables


def test_refresh_data_only_copies_catalog_and_rejects_executables(tmp_path: Path):
    src = tmp_path / "upstream_stage"
    (src / "data" / "catalog" / "parts").mkdir(parents=True)
    (src / "data" / "catalog" / "parts" / "100.jsonl").write_text('{"l":"C1"}\n', encoding="utf-8")
    (src / "data" / "manifest.json").write_text('{"version":"1.0"}\n', encoding="utf-8")
    # Put a forbidden PDF outside catalog/ (ignored) and check clean copy
    (src / "data" / "design-rules" / "rules_sources").mkdir(parents=True)
    (src / "data" / "design-rules" / "rules_sources" / "ti_appnote.pdf").write_bytes(b"%PDF-1.4")

    dst = tmp_path / "local_data"
    receipt = refresh_data_only(src, dst)
    assert receipt["executable_code_changed"] is False
    assert receipt["file_count"] == 2
    assert (dst / "catalog" / "parts" / "100.jsonl").is_file()
    assert (dst / "manifest.json").is_file()
    assert not list(dst.rglob("*.pdf"))
    assert not list(dst.rglob("*.py"))

    # Now smuggle an executable .py file inside data/catalog/ -> MUST be rejected!
    (src / "data" / "catalog" / "evil.py").write_text("import os\n", encoding="utf-8")
    with pytest.raises(DataRefreshSecurityError):
        refresh_data_only(src, tmp_path / "local_data_blocked")


def test_digikey_oauth2_v4_and_mouser_v2_preserve_full_commercial_metadata():
    dk_calls: list[tuple[str, str]] = []

    def dk_transport(method: str, url: str, headers: dict, body: bytes | None):
        dk_calls.append((method, url))
        if url == DigiKeyV4Adapter.TOKEN_URL:
            return 200, {}, json.dumps({"access_token": "tok-123", "expires_in": 600}).encode()
        assert headers["Authorization"] == "Bearer tok-123"
        assert headers["X-DIGIKEY-Client-Id"] == "cid"
        return 200, {}, json.dumps({
            "Products": [{
                "ManufacturerProductNumber": "AMS1117-3.3",
                "Manufacturer": {"Name": "AMS"},
                "Description": {"ProductDescription": "LDO 3.3V 1A SOT-223"},
                "QuantityAvailable": 4200,
                "DatasheetUrl": "https://example.com/ams1117.pdf",
                "Classifications": {"RohsStatus": "ROHS3 Compliant"},
                "ProductStatus": {"Status": "Active"},
                "ProductVariations": [{
                    "DigiKeyProductNumber": "AMS1117-3.3-CT-ND",
                    "MinimumOrderQuantity": 5,
                    "StandardPricing": [
                        {"BreakQuantity": 5, "UnitPrice": 0.42},
                        {"BreakQuantity": 100, "UnitPrice": 0.25},
                    ],
                }],
            }]
        }).encode()

    dk = DigiKeyV4Adapter(client_id="cid", client_secret="csec", transport=dk_transport)
    offers = dk.search("AMS1117-3.3")
    assert len(offers) == 1
    o = offers[0]
    assert o.status == "ok" and o.stock_qty == 4200 and o.moq == 5
    assert o.rohs == "ROHS3 Compliant" and o.lifecycle_status == "Active"
    assert o.unit_price_for_qty(100) == pytest.approx(0.25)
    # Second call reuses cached OAuth2 token (no extra /token call!)
    dk.search("AMS1117-3.3")
    assert [u for _, u in dk_calls].count(DigiKeyV4Adapter.TOKEN_URL) == 1

    mouser_urls: list[str] = []

    def mouser_transport(method: str, url: str, headers: dict, body: bytes | None):
        mouser_urls.append(url)
        return 200, {}, json.dumps({
            "Errors": [],
            "SearchResults": {
                "Parts": [{
                    "ManufacturerPartNumber": "STM32F103C8T6",
                    "Manufacturer": "STMicroelectronics",
                    "Description": "ARM Cortex-M3 MCU",
                    "AvailabilityInStock": "1530",
                    "Min": "1",
                    "ROHSStatus": "RoHS Compliant",
                    "LifecycleStatus": "Active",
                    "DataSheetUrl": "https://example.com/stm32.pdf",
                    "PriceBreaks": [
                        {"Quantity": 1, "Price": "$3.10", "Currency": "USD"},
                        {"Quantity": 10, "Price": "$2.75", "Currency": "USD"},
                    ],
                }]
            },
        }).encode()

    mouser = MouserV2Adapter(api_key="mkey", transport=mouser_transport)
    moffers = mouser.search("STM32F103C8T6")
    assert mouser_urls[0].startswith("https://api.mouser.com/api/v2/search/partnumber")
    assert len(moffers) == 1
    m = moffers[0]
    assert m.stock_qty == 1530 and m.moq == 1
    assert m.rohs == "RoHS Compliant" and m.lifecycle_status == "Active"
    assert m.unit_price_for_qty(10) == pytest.approx(2.75)
