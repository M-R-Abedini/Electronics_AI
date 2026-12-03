# SPDX-License-Identifier: Apache-2.0
"""Unified Global + Iran Parts Hub search, substitution bridge, and dual-currency BOM engine.

Combines:
  - Tier 1 (<5s) ``IranSlugIndex`` + ``bilingual_parser`` (Persian/English parametric search)
  - Tier 2 lazy live hydrators (``LionAdapter``, ``JavanAdapter``, ``IseeAdapter``)
  - Global distributors (``LcscLocalAdapter``, ``DigiKeyV4Adapter``, ``MouserV2Adapter``)
  - Vendored ``pcbparts-mcp`` ``alternatives.py`` (121 engineering compatibility rules) +
    ``land.py`` footprint land-pattern matcher (always tagged
    ``pin_compatibility="footprint_land_only"`` when only copper land geometry is verified!)
  - Dual-currency KiCad/Altium BOM costing separating:
      * Tehran Local Stock in **IRR** (plus explicitly labeled **TOMAN = IRR / 10**, zero 10x error)
      * Javan China Import PreOrder in **CNY** (never mixed into Tehran local stock!)
      * Global / JLCPCB in **USD** (never silently converted without explicit user ``fx_rates``)
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from ._upstream import alternatives as upstream_alternatives
from ._upstream import land as upstream_land
from .adapters._base import PartOffer
from .adapters.distributors import DigiKeyV4Adapter, LcscLocalAdapter, MouserV2Adapter
from .adapters.isee import IseeAdapter
from .adapters.javan import JavanAdapter
from .adapters.lion import LionAdapter
from .bilingual_parser import parse_bilingual_query
from .iran_index import IranSlugHit, IranSlugIndex


@dataclass
class BomLineInput:
    """One BOM line from a KiCad or Altium project."""

    designators: list[str]
    quantity: int
    mpn: str = ""
    value: str = ""
    package: str = ""
    description: str = ""
    lcsc: str = ""
    iran_urls: list[str] = field(default_factory=list)


_REFDES_PREFIX_RE = re.compile(r"^([A-Za-z]+)")
_IMPERIAL_PKG_RE = re.compile(r"(?<![0-9])(0201|0402|0603|0805|1206|1210|2010|2512)(?![0-9])")
_IC_PKG_RE = re.compile(
    r"\b(SOIC-?\d+|SOP-?\d+|TSSOP-?\d+|SSOP-?\d+|MSOP-?\d+|QFN-?\d+|LQFP-?\d+|"
    r"SOT-?23(?:-\d+)?|SOT-?223|SOT-?89|SOD-?123|SOD-?323|DIP-?\d+|"
    r"TO-?220(?:-\d+)?|TO-?252|TO-?263(?:-\d+)?|D2PAK|DPAK|SMA|SMB|SMC)\b",
    re.IGNORECASE,
)
_EURO_RES_RE = re.compile(r"^(\d+)[rR](\d+)$")
_EURO_KMG_RES_RE = re.compile(r"^(\d+)([kKmM])(\d+)$")
_EURO_CAP_RE = re.compile(r"^(\d+)([pPnNuU])(\d+)$")
_EURO_VOLT_RE = re.compile(r"^(\d+)[vV](\d+)$")
_BARE_RES_NUM_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kKmM]?)\s*(?:ohm|ohms|Ω|r)?$", re.IGNORECASE)
_CAP_VAL_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([pPnNuUmM])(?:f)?\b", re.IGNORECASE)


def extract_normalized_package(footprint_or_pkg: str) -> str:
    """Extract a clean normalized package code (e.g. ``0603``, ``1206``, ``SOIC-8``) from KiCad/Altium footprints."""
    raw = (footprint_or_pkg or "").strip()
    if not raw:
        return ""
    # Prefer imperial chip codes (avoid matching metric equivalents like 3216Metric after 1206)
    m_imp = _IMPERIAL_PKG_RE.search(raw)
    if m_imp:
        return m_imp.group(1)
    m_ic = _IC_PKG_RE.search(raw.replace("_", " "))
    if m_ic:
        return m_ic.group(1).upper()
    return ""


def infer_bom_category(item: BomLineInput) -> str | None:
    """Infer component category from refdes prefix, footprint name, and value/description."""
    fp_low = f"{item.package} {item.description}".lower()
    val_low = (item.value or "").lower()
    prefixes: set[str] = set()
    for d in item.designators:
        m = _REFDES_PREFIX_RE.match(d.strip())
        if m:
            prefixes.add(m.group(1).upper())

    if "potentiometer" in fp_low or "trimpot" in fp_low or prefixes & {"RV", "POT", "VR"}:
        return "potentiometer"
    if "fuse" in fp_low or prefixes & {"F", "FU"}:
        return "fuse"
    if "led" in fp_low or "led" in val_low or prefixes & {"LED", "LD"}:
        return "led"
    if "resistor" in fp_low or prefixes & {"R", "RN"}:
        return "resistor"
    if "capacitor" in fp_low or prefixes & {"C", "CP"}:
        return "capacitor"
    if "inductor" in fp_low or "ferrite" in fp_low or prefixes & {"L", "FB"}:
        return "inductor"
    if "diode" in fp_low or "zener" in fp_low or "tvs" in fp_low or prefixes & {"D", "DZ", "TVS"}:
        return "diode"
    return None


_LED_COLOR_MAP: dict[str, str] = {
    "gr": "green",
    "gn": "green",
    "grn": "green",
    "rd": "red",
    "ye": "yellow",
    "yl": "yellow",
    "yel": "yellow",
    "or": "orange",
    "org": "orange",
    "wh": "white",
    "wht": "white",
    "bl": "blue",
    "blu": "blue",
}


def normalize_passive_value(raw_value: str, category: str | None) -> str:
    """Normalize shorthand passive values (``4k7 -> 4.7kOhm``, ``100n -> 100nF``, ``5V1 -> zener 5.1V``)."""
    val = (raw_value or "").strip()
    if not val:
        return ""
    # Split off voltage/power/tolerance modifiers like "0.1uF/25V" or "10k 1%"
    head = re.split(r"[\s/]+", val, maxsplit=1)[0].strip()
    if category == "led":
        low_head = head.lower()
        return _LED_COLOR_MAP.get(low_head, val)
    if category == "resistor" or category == "potentiometer":
        if m := _EURO_KMG_RES_RE.match(head):
            unit = "kOhm" if m.group(2).lower() == "k" else "MOhm"
            return f"{m.group(1)}.{m.group(3)}{unit}"
        if m := _EURO_RES_RE.match(head):
            return f"{m.group(1)}.{m.group(2)}Ohm"
        if m := _BARE_RES_NUM_RE.match(head):
            num, mult = m.group(1), m.group(2).lower()
            unit = "kOhm" if mult == "k" else ("MOhm" if mult == "m" else "Ohm")
            return f"{num}{unit}"
        return head
    if category == "capacitor":
        if m := _EURO_CAP_RE.match(head):
            u = m.group(2).lower()
            unit = "pF" if u == "p" else ("nF" if u == "n" else "uF")
            return f"{m.group(1)}.{m.group(3)}{unit}"
        if m := _CAP_VAL_RE.match(head):
            num_s, u = m.group(1), m.group(2).lower()
            if u == "u" and num_s in ("0.1", ".1", "0.10"):
                return "100nF"
            if u == "u" and num_s in ("0.01", ".01"):
                return "10nF"
            unit = "pF" if u == "p" else ("nF" if u == "n" else ("uF" if u == "u" else "mF"))
            return f"{num_s}{unit}"
        return head
    if category == "diode":
        if m := _EURO_VOLT_RE.match(head):
            return f"zener {m.group(1)}.{m.group(2)}V"
        return val
    return val


def build_bom_search_query(item: BomLineInput) -> tuple[str, str | None]:
    """Build an enriched search query + expected category from a KiCad/Altium BOM row.

    Prevents bare passive values (e.g. ``330`` on ``R1`` or ``0.1uF/25V`` on ``C4``) from
    matching unrelated categories (capacitors / op-amps), while keeping active IC MPNs intact.
    """
    cat = infer_bom_category(item)
    pkg = extract_normalized_package(item.package)
    raw_val = (item.value or "").strip()
    raw_mpn = (item.mpn or "").strip()

    # If the BOM line has an explicit non-passive MPN (e.g. "IR2111STRPBF", "OPA197IDR"), prefer it
    if cat is None:
        base_q = raw_mpn or raw_val
        parts = [p for p in (base_q, pkg) if p]
        return " ".join(parts).strip(), None

    # For diodes with a real semiconductor part number (e.g. "1N4148W", "US1M", "BAT54S"), keep MPN + diode hint
    if cat == "diode" and raw_mpn and raw_mpn != raw_val:
        return f"{raw_mpn} {pkg}".strip(), "diode"
    if cat == "diode" and re.match(r"^(?:1n|ss|us|es|bat|bav|bas|bzx|smaj|smbj|mb|sk|sr|mbr)\w+", raw_val, re.IGNORECASE):
        return f"{raw_val} {pkg}".strip(), "diode"

    norm_val = normalize_passive_value(raw_val or raw_mpn, cat)
    if cat == "led":
        # Strip bare "LED" duplication
        color = re.sub(r"\bled\b", "", norm_val, flags=re.IGNORECASE).strip()
        parts = [p for p in ("LED", color, pkg) if p]
        return " ".join(parts).strip(), "led"
    if cat == "fuse":
        parts = [p for p in ("fuse", norm_val, pkg) if p]
        return " ".join(parts).strip(), "fuse"

    parts = [p for p in (cat, norm_val, pkg) if p]
    return " ".join(parts).strip(), cat


@dataclass
class SubstituteCandidate:
    """Ranked substitute candidate combining ``alternatives.py`` + ``land.py`` verification."""

    mpn: str
    source: str
    compatible: bool
    score: float
    pin_compatibility: str  # "footprint_land_only" | "electrical_spec_only" | "unverified"
    land_report: dict[str, Any] | None = None
    compatibility_notes: list[str] = field(default_factory=list)
    offer: dict[str, Any] | None = None


def parse_bom_csv(csv_text: str) -> list[BomLineInput]:
    """Parse standard KiCad or Altium CSV BOM exports into normalized ``BomLineInput`` rows."""
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    items: list[BomLineInput] = []
    for row in reader:
        norm = {str(k or "").strip().lower(): str(v or "").strip() for k, v in row.items()}
        refs_raw = (
            norm.get("designator")
            or norm.get("designators")
            or norm.get("reference")
            or norm.get("references")
            or norm.get("ref")
            or ""
        )
        designators = [r.strip() for r in refs_raw.replace(";", ",").split(",") if r.strip()]
        qty_raw = norm.get("qty") or norm.get("quantity") or ""
        try:
            qty = int(qty_raw) if qty_raw else max(1, len(designators))
        except ValueError:
            qty = max(1, len(designators))
        mpn = (
            norm.get("mpn")
            or norm.get("manufacturer part number")
            or norm.get("part number")
            or norm.get("comment")
            or ""
        )
        value = norm.get("value") or norm.get("comment") or ""
        pkg = norm.get("package") or norm.get("footprint") or ""
        lcsc = norm.get("lcsc") or norm.get("lcsc part") or norm.get("lcsc #") or ""
        desc = norm.get("description") or ""
        if not (mpn or value or lcsc):
            continue
        items.append(
            BomLineInput(
                designators=designators or [f"LINE{len(items) + 1}"],
                quantity=max(1, qty),
                mpn=mpn,
                value=value,
                package=pkg,
                description=desc,
                lcsc=lcsc,
            )
        )
    return items


def evaluate_land_compatibility(
    original_pads: list[dict[str, Any]],
    candidate_pads: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare copper land patterns pad-by-pad via vendored ``land.compare_land``.

    ALWAYS emits ``pin_compatibility="footprint_land_only"`` because matching pad copper
    geometry does NOT prove identical electrical pinout / signal assignment!
    """
    res = upstream_land.compare_land(original_pads, candidate_pads)
    if res is None:
        return {
            "checked": False,
            "fits": False,
            "pin_compatibility": "unverified",
            "warning": "Land pattern comparison skipped (pad count mismatch, empty pads, or >MAX_LAND_PADS).",
        }
    return {
        "checked": True,
        "fits": bool(res.get("fits", False)),
        "turn_deg": res.get("turn"),
        "max_offset_mm": res.get("max_offset_mm"),
        "renumbered": res.get("renumbered") or {},
        "kind_match": "pads" not in res,
        "pads_mismatch": res.get("pads"),
        "pin_compatibility": "footprint_land_only",
        "warning": (
            "Land geometry verified only (footprint_land_only): confirm electrical pinout in "
            "both datasheets before substituting active/polarized parts."
        ),
    }


def evaluate_substitute(
    original: dict[str, Any],
    candidate: dict[str, Any],
    *,
    subcategory: str = "",
    original_pads: list[dict[str, Any]] | None = None,
    candidate_pads: list[dict[str, Any]] | None = None,
    candidate_offer: PartOffer | None = None,
) -> SubstituteCandidate:
    """Evaluate one substitute using vendored ``alternatives.py`` (121 rules) + ``land.py``."""
    subcat = subcategory or str(original.get("subcategory") or candidate.get("subcategory") or "")
    orig_specs = dict(original.get("specs") or original.get("attributes") or {})
    cand_specs = dict(candidate.get("specs") or candidate.get("attributes") or {})

    notes: list[str] = []
    compatible = True
    score = 50.0

    rules = upstream_alternatives.COMPATIBILITY_RULES.get(subcat)
    if rules:
        orig_part = {**original, "attributes": orig_specs}
        cand_part = {**candidate, "attributes": cand_specs}
        ok, detail = upstream_alternatives.is_compatible_alternative(
            orig_part, cand_part, subcat
        )
        compatible = bool(ok)
        mismatches = list((detail or {}).get("mismatches") or (detail or {}).get("failed") or [])
        if mismatches:
            notes.extend(f"spec_mismatch:{m}" for m in mismatches)
        else:
            notes.append(f"alternatives_rule_passed:{subcat}")
        try:
            score_val, _breakdown = upstream_alternatives.score_alternative(
                cand_part, orig_part, None
            )
            score = float(score_val)
        except (KeyError, TypeError, ValueError):
            score = 80.0 if compatible else 20.0
    else:
        # Fallback package & family check when subcategory has no dedicated table rule
        orig_pkg = str(original.get("package") or "").strip().lower()
        cand_pkg = str(candidate.get("package") or "").strip().lower()
        pkg_warn = upstream_alternatives.package_warning(cand_pkg or None, orig_pkg or None)
        if pkg_warn:
            notes.append(pkg_warn)
            score -= 20.0
        fam_orig = upstream_alternatives.part_family(str(original.get("mpn") or ""))
        fam_cand = upstream_alternatives.part_family(str(candidate.get("mpn") or ""))
        if fam_orig and fam_cand and fam_orig == fam_cand:
            notes.append(f"same_part_family:{fam_orig}")
            score += 25.0

    land_report: dict[str, Any] | None = None
    pin_compat = "electrical_spec_only" if rules else "unverified"
    if original_pads is not None and candidate_pads is not None:
        land_report = evaluate_land_compatibility(original_pads, candidate_pads)
        pin_compat = land_report["pin_compatibility"]  # Explicitly "footprint_land_only" when checked!
        if land_report["checked"]:
            if land_report["fits"]:
                score += 20.0
                if land_report.get("renumbered"):
                    notes.append(f"land_renumbered_pads:{land_report['renumbered']}")
                    score -= 10.0
                if land_report.get("turn_deg") not in (0, None):
                    notes.append(f"land_rotation_offset_deg:{land_report['turn_deg']}")
            else:
                compatible = False
                notes.append("land_pattern_incompatible")
                score -= 40.0

    return SubstituteCandidate(
        mpn=str(candidate.get("mpn") or (candidate_offer.mpn if candidate_offer else "")),
        source=str(candidate.get("source") or (candidate_offer.source if candidate_offer else "catalog")),
        compatible=compatible,
        score=round(score, 2),
        pin_compatibility=pin_compat,
        land_report=land_report,
        compatibility_notes=notes,
        offer=candidate_offer.to_dict() if candidate_offer else None,
    )


def _offer_to_irr(unit_price: float, currency: str) -> tuple[float | None, str | None]:
    """Convert Iranian domestic currencies (IRR / TOMAN) cleanly to IRR with zero 10x error.

    NEVER converts USD or CNY here!
    """
    cur = (currency or "").upper()
    if cur == "IRR":
        return float(unit_price), None
    if cur == "TOMAN":
        return float(unit_price) * 10.0, "converted_explicit_toman_to_irr_x10"
    return None, None


class PartsHub:
    """Unified Global + Iranian parts search, lazy hydration, substitution & BOM engine."""

    def __init__(
        self,
        *,
        iran_index: IranSlugIndex | None = None,
        lion: LionAdapter | None = None,
        javan: JavanAdapter | None = None,
        isee: IseeAdapter | None = None,
        lcsc: LcscLocalAdapter | None = None,
        digikey: DigiKeyV4Adapter | None = None,
        mouser: MouserV2Adapter | None = None,
    ) -> None:
        self.iran_index = iran_index
        self.lion = lion or LionAdapter()
        self.javan = javan or JavanAdapter()
        self.isee = isee or IseeAdapter()
        self.lcsc = lcsc
        self.digikey = digikey
        self.mouser = mouser

    def hydrate_iran_url(self, url: str, *, force_refresh: bool = False) -> list[PartOffer]:
        low = (url or "").lower()
        if "lionelectronic.ir" in low:
            return [self.lion.fetch_offer(url, force_refresh=force_refresh)]
        if "javanelec.com" in low:
            return [self.javan.fetch_offer(url, force_refresh=force_refresh)]
        if "isee.sisoog.com" in low:
            return self.isee.fetch_product_url(url, force_refresh=force_refresh)
        return [
            PartOffer(
                source="unknown",
                status="unavailable",
                fulfillment_mode="unknown",
                url=url,
                parser_warning=f"No Iranian adapter registered for URL: {url!r}",
            )
        ]

    def search_iran(
        self,
        query: str,
        *,
        hydrate_top: int = 5,
        include_preorder: bool = False,
        store: str | None = None,
        limit: int = 20,
        expected_category: str | None = None,
    ) -> dict[str, Any]:
        """Two-tier bilingual search: <5s FTS5 slug index + lazy live hydration filtered on local stock."""
        bq = parse_bilingual_query(query)
        slug_hits: list[IranSlugHit] = (
            self.iran_index.search(
                query,
                store=store,
                limit=limit,
                expected_category=expected_category,
                strict_category=bool(expected_category),
            )
            if self.iran_index
            else []
        )

        local_stock: list[dict[str, Any]] = []
        preorder_offers: list[dict[str, Any]] = []
        out_of_stock: list[dict[str, Any]] = []
        parser_warnings: list[str] = []

        # Also check authorized local ISEE catalog if configured (zero network!)
        for isee_off in self.isee.search_local_catalog(bq.english_query or query, limit=limit):
            if isee_off.fulfillment_mode == "iran_local_stock":
                local_stock.append(isee_off.to_dict())
            else:
                out_of_stock.append(isee_off.to_dict())

        for hit in slug_hits[: max(0, int(hydrate_top))]:
            offers = self.hydrate_iran_url(hit.url)
            for off in offers:
                if off.status == "parser_unavailable":
                    parser_warnings.append(
                        f"[{off.source}] {off.parser_warning or 'parser_unavailable'} ({hit.url})"
                    )
                    continue
                if off.fulfillment_mode == "iran_local_stock":
                    local_stock.append(off.to_dict())
                elif off.fulfillment_mode == "iran_import_preorder":
                    preorder_offers.append(off.to_dict())
                elif off.fulfillment_mode == "out_of_stock":
                    out_of_stock.append(off.to_dict())

        result: dict[str, Any] = {
            "query": bq.to_dict(),
            "slug_hit_count": len(slug_hits),
            "slug_hits": [asdict(h) for h in slug_hits],
            "local_stock_offers": local_stock,
            "excluded_preorder_count": len(preorder_offers),
            "out_of_stock_count": len(out_of_stock),
            "parser_warnings": parser_warnings,
        }
        if include_preorder:
            result["import_preorder_offers"] = preorder_offers
        return result

    def audit_bom_dual_currency(
        self,
        bom_items: Iterable[BomLineInput | dict[str, Any]],
        *,
        board_qty: int = 1,
        fx_rates: dict[str, float] | None = None,
        hydrate_limit_per_line: int = 3,
        global_offer_resolver: Callable[[BomLineInput, int], list[PartOffer]] | None = None,
        iran_offer_resolver: Callable[[BomLineInput, int], list[PartOffer]] | None = None,
    ) -> dict[str, Any]:
        """Audit & cost a KiCad/Altium BOM simultaneously in IRR/TOMAN (Tehran) and USD (Global/JLCPCB).

        Hard financial invariants:
          - Tehran local stock (``fulfillment_mode == "iran_local_stock"``) is summed in ``IRR``
            and displayed alongside ``iran_local_toman_equiv = iran_local_irr / 10`` (zero 10x error!).
          - Javan China import pre-order (``fulfillment_mode == "iran_import_preorder"``, ``CNY``)
            is isolated in ``iran_import_preorder_cny`` and NEVER merged into Tehran local stock!
          - Global / JLCPCB offers are summed separately in ``USD``.
          - Cross-currency conversion (``USD/CNY -> IRR``) is NEVER guessed; it is only computed
            if the caller explicitly supplies ``fx_rates`` (e.g. ``{"USD_TO_IRR": ..., "CNY_TO_IRR": ...}``).
          - Store ``parser_unavailable`` responses are recorded in ``parser_warnings`` cleanly
            without crashing the BOM audit.
        """
        boards = max(1, int(board_qty))
        lines_out: list[dict[str, Any]] = []
        all_parser_warnings: list[str] = []

        total_iran_local_irr = 0.0
        total_iran_preorder_cny = 0.0
        total_global_usd = 0.0
        iran_local_covered = 0
        iran_preorder_only = 0
        global_covered = 0

        normalized_items: list[BomLineInput] = []
        for raw_item in bom_items:
            if isinstance(raw_item, BomLineInput):
                normalized_items.append(raw_item)
            elif isinstance(raw_item, dict):
                normalized_items.append(
                    BomLineInput(
                        designators=list(raw_item.get("designators") or []),
                        quantity=int(raw_item.get("quantity") or max(1, len(raw_item.get("designators") or []))),
                        mpn=str(raw_item.get("mpn") or ""),
                        value=str(raw_item.get("value") or ""),
                        package=str(raw_item.get("package") or ""),
                        description=str(raw_item.get("description") or ""),
                        lcsc=str(raw_item.get("lcsc") or ""),
                        iran_urls=list(raw_item.get("iran_urls") or []),
                    )
                )

        for item in normalized_items:
            req_qty = max(1, item.quantity * boards)
            query_str, expected_cat = build_bom_search_query(item)
            line_warnings: list[str] = []

            # 1. Resolve Iranian offers (injected resolver OR direct URLs OR Tier 1+2 index/hydrators)
            iran_offers: list[PartOffer] = []
            if iran_offer_resolver is not None:
                iran_offers = list(iran_offer_resolver(item, req_qty))
            else:
                urls_to_check = list(item.iran_urls)
                if not urls_to_check and self.iran_index is not None and query_str:
                    slug_hits = self.iran_index.search(
                        query_str,
                        limit=hydrate_limit_per_line,
                        expected_category=expected_cat,
                        strict_category=bool(expected_cat),
                    )
                    urls_to_check = [h.url for h in slug_hits]
                for u in urls_to_check[:hydrate_limit_per_line]:
                    iran_offers.extend(self.hydrate_iran_url(u))
                if self.isee.local_catalog_path is not None and query_str:
                    iran_offers.extend(self.isee.search_local_catalog(item.mpn or query_str, limit=3))

            # Classify Iran offers strictly!
            local_candidates: list[tuple[float, PartOffer, str | None]] = []
            preorder_candidates: list[tuple[float, PartOffer]] = []
            for off in iran_offers:
                if off.status == "parser_unavailable":
                    msg = f"[{off.source}] {off.parser_warning or 'parser_unavailable'}"
                    line_warnings.append(msg)
                    all_parser_warnings.append(msg)
                    continue
                if off.status != "ok":
                    continue
                up = off.unit_price_for_qty(req_qty)
                if off.fulfillment_mode == "iran_local_stock" and up is not None:
                    irr_unit, conv_note = _offer_to_irr(up, off.currency)
                    if irr_unit is not None:
                        local_candidates.append((irr_unit, off, conv_note))
                elif off.fulfillment_mode == "iran_import_preorder" and up is not None:
                    preorder_candidates.append((up, off))

            best_iran_local: dict[str, Any] | None = None
            best_iran_preorder: dict[str, Any] | None = None

            if local_candidates:
                local_candidates.sort(key=lambda t: t[0])
                irr_unit, chosen, conv_note = local_candidates[0]
                ext_irr = round(irr_unit * req_qty, 2)
                total_iran_local_irr += ext_irr
                iran_local_covered += 1
                best_iran_local = {
                    "source": chosen.source,
                    "mpn": chosen.mpn,
                    "url": chosen.url,
                    "fulfillment_mode": "iran_local_stock",
                    "native_currency": chosen.currency,
                    "unit_price_irr": round(irr_unit, 2),
                    "extended_price_irr": ext_irr,
                    "unit_price_toman_equiv": round(irr_unit / 10.0, 2),
                    "extended_price_toman_equiv": round(ext_irr / 10.0, 2),
                    "stock_qty": chosen.stock_qty,
                    "conversion_note": conv_note,
                }
            elif preorder_candidates:
                preorder_candidates.sort(key=lambda t: t[0])
                pre_unit, chosen = preorder_candidates[0]
                ext_pre = round(pre_unit * req_qty, 4)
                if chosen.currency.upper() == "CNY":
                    total_iran_preorder_cny += ext_pre
                iran_preorder_only += 1
                best_iran_preorder = {
                    "source": chosen.source,
                    "mpn": chosen.mpn,
                    "url": chosen.url,
                    "fulfillment_mode": "iran_import_preorder",
                    "currency": chosen.currency,
                    "unit_price": pre_unit,
                    "extended_price": ext_pre,
                    "note": "China import preorder only — NOT Tehran local stock; excluded from IRR local total.",
                }

            # 2. Resolve Global / JLCPCB offers (USD)
            global_offers: list[PartOffer] = []
            if global_offer_resolver is not None:
                global_offers = list(global_offer_resolver(item, req_qty))
            else:
                q_global = item.lcsc or item.mpn or query_str
                if self.lcsc is not None and q_global:
                    global_offers.extend(self.lcsc.lookup_mpn_or_lcsc(q_global, limit=3))
                if not global_offers and self.mouser is not None and item.mpn:
                    global_offers.extend(self.mouser.search(item.mpn, exact_partnumber=True, limit=3))
                if not global_offers and self.digikey is not None and item.mpn:
                    global_offers.extend(self.digikey.search(item.mpn, limit=3))

            usd_candidates: list[tuple[float, PartOffer]] = []
            for off in global_offers:
                if off.status != "ok" or not off.in_stock:
                    continue
                if off.currency.upper() != "USD":
                    continue
                up = off.unit_price_for_qty(req_qty)
                if up is not None:
                    usd_candidates.append((up, off))

            best_global: dict[str, Any] | None = None
            if usd_candidates:
                usd_candidates.sort(key=lambda t: t[0])
                usd_unit, chosen = usd_candidates[0]
                ext_usd = round(usd_unit * req_qty, 4)
                total_global_usd += ext_usd
                global_covered += 1
                best_global = {
                    "source": chosen.source,
                    "mpn": chosen.mpn,
                    "sku": chosen.sku,
                    "url": chosen.url,
                    "currency": "USD",
                    "unit_price_usd": usd_unit,
                    "extended_price_usd": ext_usd,
                    "stock_qty": chosen.stock_qty,
                    "moq": chosen.moq,
                    "rohs": chosen.rohs,
                    "lifecycle_status": chosen.lifecycle_status,
                }

            lines_out.append({
                "designators": item.designators,
                "mpn": item.mpn,
                "value": item.value,
                "package": item.package,
                "required_qty": req_qty,
                "iran_local": best_iran_local,
                "iran_import_preorder": best_iran_preorder,
                "global_usd": best_global,
                "warnings": line_warnings,
            })

        total_lines = len(normalized_items)
        combined_fx: dict[str, Any] | None = None
        if fx_rates:
            usd_to_irr = fx_rates.get("USD_TO_IRR")
            cny_to_irr = fx_rates.get("CNY_TO_IRR")
            combined_fx = {
                "fx_rates_supplied_by_user": dict(fx_rates),
                "global_usd_in_irr": round(total_global_usd * float(usd_to_irr), 2) if usd_to_irr else None,
                "iran_preorder_cny_in_irr": round(total_iran_preorder_cny * float(cny_to_irr), 2) if cny_to_irr else None,
            }

        return {
            "board_qty": boards,
            "line_count": total_lines,
            "coverage": {
                "iran_local_stock_lines": iran_local_covered,
                "iran_import_preorder_only_lines": iran_preorder_only,
                "global_usd_lines": global_covered,
            },
            "totals": {
                "iran_local_irr": round(total_iran_local_irr, 2),
                "iran_local_toman_equiv": round(total_iran_local_irr / 10.0, 2),
                "iran_local_currency_note": "1 TOMAN = 10 IRR; Tehran local stock ONLY (PreOrder CNY excluded).",
                "iran_import_preorder_cny": round(total_iran_preorder_cny, 4),
                "global_usd": round(total_global_usd, 4),
                "combined_with_fx": combined_fx,
            },
            "parser_warnings": all_parser_warnings,
            "lines": lines_out,
        }
