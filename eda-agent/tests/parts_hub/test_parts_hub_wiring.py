# SPDX-License-Identifier: Apache-2.0
"""Verify that PartsHub MCP and suite facades wire configured Iran + global adapters."""

from __future__ import annotations

import json
from pathlib import Path

from eda_agent.tools.parts_hub import (
    build_configured_parts_hub,
    default_iran_index_path,
)


def test_build_configured_parts_hub_unconfigured_stays_none(monkeypatch, tmp_path: Path):
    for var in (
        "DIGIKEY_CLIENT_ID",
        "DIGIKEY_CLIENT_SECRET",
        "MOUSER_API_KEY",
        "LCSC_DB_PATH",
        "JLCPCB_DB_PATH",
        "PCBPARTS_DB_PATH",
        "ISEE_LOCAL_CATALOG",
    ):
        monkeypatch.delenv(var, raising=False)

    hub = build_configured_parts_hub(iran_index=None, data_dir=tmp_path)
    assert hub.digikey is None
    assert hub.mouser is None
    assert hub.lcsc is None
    assert hub.isee.local_catalog_path is None


def test_build_configured_parts_hub_reads_config_json(monkeypatch, tmp_path: Path):
    for var in (
        "DIGIKEY_CLIENT_ID",
        "DIGIKEY_CLIENT_SECRET",
        "MOUSER_API_KEY",
        "LCSC_DB_PATH",
        "JLCPCB_DB_PATH",
        "PCBPARTS_DB_PATH",
        "ISEE_LOCAL_CATALOG",
    ):
        monkeypatch.delenv(var, raising=False)

    isee_cat = tmp_path / "isee.json"
    isee_cat.write_text(json.dumps({"observed_at_utc": "2026-12-07T00:00:00Z", "results": []}), encoding="utf-8")
    lcsc_db = tmp_path / "components.db"
    lcsc_db.write_bytes(b"placeholder")

    cfg = {
        "supply_chain": {
            "isee_catalog": str(isee_cat),
            "lcsc_db_path": str(lcsc_db),
            "digikey": {"client_id": "dk-id", "client_secret": "dk-sec"},
            "mouser": {"api_key": "mouser-test-key"},
        }
    }
    (tmp_path / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    hub = build_configured_parts_hub(iran_index=None, data_dir=tmp_path)
    assert hub.digikey is not None
    assert hub.mouser is not None
    assert hub.lcsc is not None
    assert hub.isee.local_catalog_path == isee_cat


def test_build_configured_parts_hub_env_overrides_config(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("MOUSER_API_KEY", "env-mouser-key")
    monkeypatch.setenv("DIGIKEY_CLIENT_ID", "env-dk-id")
    monkeypatch.setenv("DIGIKEY_CLIENT_SECRET", "env-dk-sec")

    hub = build_configured_parts_hub(iran_index=None, data_dir=tmp_path)
    assert hub.mouser is not None
    assert hub.mouser._key() == "env-mouser-key"
    assert hub.digikey is not None
    assert hub.digikey._creds() == ("env-dk-id", "env-dk-sec")


def test_default_iran_index_path_legacy_underscore_fallback(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("ELECTRONICS_AI_RUNTIME", raising=False)
    monkeypatch.delenv("ELECTRONICS_AI_PLUGIN_DATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    primary = tmp_path / ".electronics-ai" / "parts_hub" / "iran_slugs.db"
    legacy = tmp_path / ".electronics_ai" / "parts_hub" / "iran_slugs.db"

    # Neither exists -> returns canonical hyphenated primary path
    assert default_iran_index_path() == primary

    # Only legacy underscore path exists -> falls back cleanly
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"sqlite")
    assert default_iran_index_path() == legacy

    # Primary exists -> prefers primary
    primary.parent.mkdir(parents=True, exist_ok=True)
    primary.write_bytes(b"sqlite")
    assert default_iran_index_path() == primary
