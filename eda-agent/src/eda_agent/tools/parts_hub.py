# SPDX-License-Identifier: Apache-2.0
"""MCP tools for the Unified Global + Iran Parts Hub (Phase 3)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

__all__ = ["build_configured_parts_hub", "default_iran_index_path", "register_parts_hub_tools"]


def _plugin_data_root() -> Path:
    base = (
        os.environ.get("ELECTRONICS_AI_PLUGIN_DATA")
        or os.environ.get("ELECTRONICS_AI_RUNTIME")
    )
    if base:
        return Path(base)
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return Path(codex_home) / "plugins" / "data" / "mcp-electronics-ai"
    return Path.home() / ".codex" / "plugins" / "data" / "mcp-electronics-ai"


def _load_supply_config(data_dir: Path | None = None) -> dict[str, Any]:
    root = Path(data_dir) if data_dir else _plugin_data_root()
    cfg_path = root / "config.json"
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        sc = raw.get("supply_chain") if isinstance(raw, dict) else None
        return sc if isinstance(sc, dict) else {}
    except (OSError, ValueError):
        return {}


def build_configured_parts_hub(
    iran_index: Any | None = None,
    *,
    data_dir: Path | str | None = None,
) -> Any:
    """Build a PartsHub wired with all locally configured Iran and global adapters.

    Reads optional credentials and local catalog paths from environment variables
    and ``<PLUGIN_DATA>/config.json`` (never echoes secrets). Unconfigured
    adapters stay ``None`` so zero unwanted network calls happen.
    """
    from eda_agent.parts_hub.adapters.distributors import (
        DigiKeyV4Adapter,
        LcscLocalAdapter,
        MouserV2Adapter,
    )
    from eda_agent.parts_hub.adapters.isee import IseeAdapter
    from eda_agent.parts_hub.bom_engine import PartsHub

    sc = _load_supply_config(Path(data_dir) if data_dir else None)

    isee_raw = (
        os.environ.get("ISEE_LOCAL_CATALOG", "").strip()
        or str(sc.get("isee_catalog") or "").strip()
    )
    isee_path = Path(isee_raw).expanduser() if isee_raw else None
    isee = IseeAdapter(local_catalog_path=isee_path if (isee_path and isee_path.is_file()) else None)

    lcsc_raw = (
        os.environ.get("LCSC_DB_PATH", "").strip()
        or os.environ.get("JLCPCB_DB_PATH", "").strip()
        or os.environ.get("PCBPARTS_DB_PATH", "").strip()
        or str(sc.get("lcsc_db_path") or "").strip()
    )
    lcsc_path = Path(lcsc_raw).expanduser() if lcsc_raw else None
    lcsc = LcscLocalAdapter(lcsc_path) if (lcsc_path and lcsc_path.is_file()) else None

    dk_cfg = sc.get("digikey") if isinstance(sc.get("digikey"), dict) else {}
    dk_cid = os.environ.get("DIGIKEY_CLIENT_ID", "").strip() or str(dk_cfg.get("client_id") or "").strip()
    dk_sec = os.environ.get("DIGIKEY_CLIENT_SECRET", "").strip() or str(dk_cfg.get("client_secret") or "").strip()
    digikey = DigiKeyV4Adapter(client_id=dk_cid, client_secret=dk_sec) if (dk_cid and dk_sec) else None

    mouser_cfg = sc.get("mouser") if isinstance(sc.get("mouser"), dict) else {}
    mouser_key = os.environ.get("MOUSER_API_KEY", "").strip() or str(mouser_cfg.get("api_key") or "").strip()
    mouser = MouserV2Adapter(api_key=mouser_key) if mouser_key else None

    return PartsHub(
        iran_index=iran_index,
        isee=isee,
        lcsc=lcsc,
        digikey=digikey,
        mouser=mouser,
    )


def default_iran_index_path() -> Path:
    """Default persistent cache path for the Tier-1 Lion + Javan FTS5 slug database."""
    base = (
        os.environ.get("ELECTRONICS_AI_RUNTIME")
        or os.environ.get("ELECTRONICS_AI_PLUGIN_DATA")
    )
    if base:
        return Path(base) / "parts_hub" / "iran_slugs.db"
    primary = Path.home() / ".electronics-ai" / "parts_hub" / "iran_slugs.db"
    if primary.is_file():
        return primary
    legacy = Path.home() / ".electronics_ai" / "parts_hub" / "iran_slugs.db"
    if legacy.is_file():
        return legacy
    return primary


def _resolve_db_path(db_path: str) -> Path:
    raw = (db_path or "").strip()
    return Path(raw).expanduser().resolve() if raw else default_iran_index_path()


def register_parts_hub_tools(mcp) -> None:
    """Register the 4 EDA-agnostic Global + Iran Parts Hub MCP tools."""

    @mcp.tool()
    async def part_hub_refresh_iran_index(
        db_path: str = "",
        timeout_s: float = 25.0,
    ) -> dict[str, Any]:
        """Rebuild the Tier-1 Iranian market FTS5 slug index (Lion Electronic + Javan Electronic) in <5 seconds.

        Fetches ONLY the 3 public XML sitemaps (zero product-page crawling), decodes Persian/English
        slugs with Arabic/Persian character & digit folding, and atomically writes the SQLite FTS5
        database for instant offline parametric & MPN searches via ``part_hub_search_iran``.

        Args:
            db_path: Optional custom path for the SQLite index DB. Defaults to the user runtime cache.
            timeout_s: Network timeout in seconds per sitemap XML fetch (default 25.0).
        """
        from eda_agent.parts_hub.iran_index import IranSlugIndex

        target = _resolve_db_path(db_path)
        try:
            idx = IranSlugIndex(target)
            stats = idx.refresh_from_sitemaps(timeout=max(3.0, float(timeout_s)))
            return {"ok": True, **stats}
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "reason": f"Failed to refresh Iran sitemap slug index: {exc}",
                "db_path": str(target),
            }

    @mcp.tool()
    async def part_hub_search_iran(
        query: str,
        hydrate_top: int = 0,
        include_preorder: bool = False,
        store: str = "",
        expected_category: str = "",
        limit: int = 15,
        db_path: str = "",
    ) -> dict[str, Any]:
        """Search Iranian electronics suppliers (Lion Electronic, Javan Electronic, ISEE local) with bilingual Persian/English queries.

        Supports Persian parametric queries (e.g. ``مقاومت ۱۰ کیلو اهم 0603``, ``خازن ۱۰۰ نانو 0603``),
        European shorthand (``4k7``, ``2K4``, ``100n``, ``5V1``), and exact/family MPN lookup.
        Tier 1 runs strictly offline against the local FTS5 slug DB; set ``hydrate_top > 0`` to
        lazily fetch live Tehran local stock/IRR pricing (excluding Javan China PreOrder CNY unless
        ``include_preorder=True``).

        Args:
            query: Persian, English, or mixed component query / MPN.
            hydrate_top: Number of top slug hits to lazily hydrate live (0 = offline FTS5 only).
            include_preorder: If True, also include Javan China PreOrder (CNY) offers in a separate list.
            store: Optional store filter (``"lion"`` or ``"javan"``; empty = all).
            expected_category: Optional strict category filter (``"resistor"``, ``"capacitor"``, ``"inductor"``,
                ``"diode"``, ``"led"``, ``"potentiometer"``, ``"fuse"``).
            limit: Maximum number of slug hits to return (1..50).
            db_path: Optional path to the SQLite slug index DB.
        """
        from eda_agent.parts_hub.iran_index import IranSlugIndex

        q = (query or "").strip()
        if not q:
            return {
                "ok": False,
                "reason": "Query string is required to search Iranian component suppliers.",
            }
        target = _resolve_db_path(db_path)
        if not target.is_file():
            return {
                "ok": False,
                "reason": (
                    f"Iran slug index database not found at {target}; "
                    "run part_hub_refresh_iran_index first to build it."
                ),
                "db_path": str(target),
            }
        try:
            idx = IranSlugIndex(target)
            hub = build_configured_parts_hub(iran_index=idx)
            lim = max(1, min(50, int(limit)))
            hyd = max(0, min(10, int(hydrate_top)))
            res = hub.search_iran(
                q,
                hydrate_top=hyd,
                include_preorder=bool(include_preorder),
                store=(store or "").strip().lower() or None,
                limit=lim,
                expected_category=(expected_category or "").strip().lower() or None,
            )
            return {"ok": True, "db_path": str(target), **res}
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "reason": f"Iran parts hub search failed: {exc}",
            }

    @mcp.tool()
    async def part_hub_audit_bom_dual_currency(
        bom_csv: str = "",
        bom_items: list[dict[str, Any]] | None = None,
        board_qty: int = 1,
        hydrate_limit_per_line: int = 0,
        fx_rates: dict[str, float] | None = None,
        db_path: str = "",
    ) -> dict[str, Any]:
        """Audit and cost a KiCad or Altium BOM simultaneously in IRR/TOMAN (Tehran local) and USD (Global).

        Enriches passive BOM lines automatically (normalizing ``4k7``, ``2K4``, ``330``, ``0.1uF/25V``,
        ``5V1``, LED colors, and KiCad footprint package names) and enforces strict category matching.
        Separates Tehran local stock (IRR + ``TOMAN = IRR / 10``), Javan China PreOrder (CNY), and
        Global stock (USD) without ever silently inventing FX conversions.

        Args:
            bom_csv: Optional KiCad/Altium CSV BOM text (with Designator/Value/Footprint/MPN/Qty columns).
            bom_items: Optional structured list of BOM dicts (``designators``, ``quantity``, ``mpn``,
                ``value``, ``package``, ``lcsc``, ``iran_urls``).
            board_qty: Number of boards to cost (default 1).
            hydrate_limit_per_line: Live Iranian URLs to hydrate per line (0 = offline Tier-1 slug preview only).
            fx_rates: Optional user-supplied conversion dict (e.g. ``{"USD_TO_IRR": ..., "CNY_TO_IRR": ...}``).
            db_path: Optional path to the SQLite Iran slug index DB.
        """
        from eda_agent.parts_hub.bom_engine import (
            BomLineInput,
            build_bom_search_query,
            parse_bom_csv,
        )
        from eda_agent.parts_hub.iran_index import IranSlugIndex

        items: list[BomLineInput] = []
        if (bom_csv or "").strip():
            items.extend(parse_bom_csv(bom_csv))
        if bom_items:
            for raw in bom_items:
                if not isinstance(raw, dict):
                    continue
                des = list(raw.get("designators") or [])
                items.append(
                    BomLineInput(
                        designators=des or [f"LINE{len(items) + 1}"],
                        quantity=max(1, int(raw.get("quantity") or max(1, len(des)))),
                        mpn=str(raw.get("mpn") or ""),
                        value=str(raw.get("value") or ""),
                        package=str(raw.get("package") or raw.get("footprint") or ""),
                        description=str(raw.get("description") or ""),
                        lcsc=str(raw.get("lcsc") or ""),
                        iran_urls=list(raw.get("iran_urls") or []),
                    )
                )
        if not items:
            return {
                "ok": False,
                "reason": "Provide either non-empty bom_csv or bom_items to run a dual-currency BOM audit.",
            }
        target = _resolve_db_path(db_path)
        idx = IranSlugIndex(target) if target.is_file() else None
        try:
            hub = build_configured_parts_hub(iran_index=idx)
            hyd = max(0, min(5, int(hydrate_limit_per_line)))
            report = hub.audit_bom_dual_currency(
                items,
                board_qty=max(1, int(board_qty)),
                fx_rates=fx_rates or None,
                hydrate_limit_per_line=hyd,
            )
            # Attach fast offline Tier-1 enriched slug matches per line whenever the DB exists
            if idx is not None and hyd == 0:
                matched_preview = 0
                for item, row in zip(items, report["lines"], strict=True):
                    q, cat = build_bom_search_query(item)
                    hits = idx.search(q, limit=3, expected_category=cat, strict_category=bool(cat))
                    row["enriched_query"] = q
                    row["inferred_category"] = cat
                    row["iran_slug_matches"] = [asdict(h) for h in hits]
                    if hits:
                        matched_preview += 1
                report["coverage"]["iran_tier1_slug_matched_lines"] = matched_preview
            return {
                "ok": True,
                "iran_index_loaded": idx is not None,
                "db_path": str(target),
                **report,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "reason": f"Dual-currency BOM audit failed: {exc}",
            }

    @mcp.tool()
    async def part_hub_find_substitutes(
        original: dict[str, Any],
        candidates: list[dict[str, Any]],
        subcategory: str = "",
        original_pads: list[dict[str, Any]] | None = None,
        candidate_pads_by_mpn: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Rank engineering-verified component substitutes using 121 parametric rules + copper land-pattern checks.

        Evaluates each candidate via vendored ``alternatives.py`` and optional ``land.py`` pad-by-pad
        geometry comparison (explicitly tagged ``pin_compatibility="footprint_land_only"`` whenever only
        copper land geometry was checked so engineers verify electrical pinout in datasheets).

        Args:
            original: Original component dict (``mpn``, ``package``, ``subcategory``, ``specs``/``attributes``).
            candidates: List of candidate component dicts in the same format.
            subcategory: Optional engineering rule subcategory (e.g. ``"MLCC"``, ``"MOSFET"``, ``"LDO"``).
            original_pads: Optional list of original footprint pad dicts for copper land verification.
            candidate_pads_by_mpn: Optional map ``{candidate_mpn: [pad_dicts]}`` for land-pattern checking.
        """
        from eda_agent.parts_hub.bom_engine import evaluate_substitute

        if not isinstance(original, dict) or not original:
            return {
                "ok": False,
                "reason": "Provide a non-empty original component dictionary with specs or mpn.",
            }
        if not candidates:
            return {
                "ok": False,
                "reason": "Provide at least one candidate component dictionary to evaluate substitutes.",
            }
        pad_map = candidate_pads_by_mpn or {}
        try:
            ranked = []
            for cand in candidates:
                if not isinstance(cand, dict):
                    continue
                mpn = str(cand.get("mpn") or "")
                c_pads = pad_map.get(mpn) if original_pads is not None else None
                res = evaluate_substitute(
                    original,
                    cand,
                    subcategory=subcategory,
                    original_pads=original_pads,
                    candidate_pads=c_pads,
                )
                ranked.append(asdict(res))
            ranked.sort(key=lambda r: (not r["compatible"], -float(r["score"]), r["mpn"]))
            return {
                "ok": True,
                "original_mpn": str(original.get("mpn") or ""),
                "subcategory": subcategory or str(original.get("subcategory") or ""),
                "compatible_count": sum(1 for r in ranked if r["compatible"]),
                "total_evaluated": len(ranked),
                "candidates": ranked,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "reason": f"Substitute evaluation failed: {exc}",
            }
