# SPDX-License-Identifier: Apache-2.0
"""Unified Global + Iran Parts Hub (`eda_agent.parts_hub`).

Reuses pinned ``pcbparts-mcp`` core (``smart_parser``, 121-rule ``alternatives.py``,
``land.py``, SQLite catalog readers guarded by ``schema_guard``) alongside a two-tier
Iranian market engine (<5s sitemap-slug FTS5 index + lazy 6h-cached Lion/Javan/ISEE
hydrators) and official global distributor adapters (DigiKey OAuth2 v4, Mouser api/v2,
JLCPCB/LCSC).
"""

from ._upstream import PINNED_UPSTREAM_REPO, PINNED_UPSTREAM_SHA
from .adapters import (
    DigiKeyV4Adapter,
    HostRateLimiter,
    IseeAdapter,
    JavanAdapter,
    LcscLocalAdapter,
    LionAdapter,
    MouserV2Adapter,
    PartOffer,
    PriceBreak,
    SQLiteHydrationCache,
    parse_isee_html,
    parse_javan_product_html,
    parse_lion_product_html,
)
from .bilingual_parser import (
    BilingualParsedQuery,
    normalize_persian_text,
    parse_bilingual_query,
    translate_persian_to_english,
)
from .bom_engine import (
    BomLineInput,
    PartsHub,
    SubstituteCandidate,
    evaluate_land_compatibility,
    evaluate_substitute,
    parse_bom_csv,
)
from .iran_index import (
    IranSlugHit,
    IranSlugIndex,
    IranSlugRecord,
    discover_javan_product_sitemaps,
    parse_javan_sitemap_xml,
    parse_lion_sitemap_xml,
)
from .schema_guard import (
    DataRefreshSecurityError,
    PinVerificationResult,
    SchemaMismatchError,
    open_validated_catalog,
    refresh_data_only,
    validate_catalog_db,
    verify_upstream_pin,
)

__all__ = [
    "PINNED_UPSTREAM_REPO",
    "PINNED_UPSTREAM_SHA",
    "BilingualParsedQuery",
    "BomLineInput",
    "DataRefreshSecurityError",
    "DigiKeyV4Adapter",
    "HostRateLimiter",
    "IranSlugHit",
    "IranSlugIndex",
    "IranSlugRecord",
    "IseeAdapter",
    "JavanAdapter",
    "LcscLocalAdapter",
    "LionAdapter",
    "MouserV2Adapter",
    "PartOffer",
    "PartsHub",
    "PinVerificationResult",
    "PriceBreak",
    "SQLiteHydrationCache",
    "SchemaMismatchError",
    "SubstituteCandidate",
    "discover_javan_product_sitemaps",
    "evaluate_land_compatibility",
    "evaluate_substitute",
    "normalize_persian_text",
    "open_validated_catalog",
    "parse_bilingual_query",
    "parse_bom_csv",
    "parse_isee_html",
    "parse_javan_product_html",
    "parse_javan_sitemap_xml",
    "parse_lion_product_html",
    "parse_lion_sitemap_xml",
    "refresh_data_only",
    "translate_persian_to_english",
    "validate_catalog_db",
    "verify_upstream_pin",
]
