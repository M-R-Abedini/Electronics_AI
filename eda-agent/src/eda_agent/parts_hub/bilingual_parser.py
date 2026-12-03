# SPDX-License-Identifier: Apache-2.0
"""Bilingual (Persian + English) parametric query normalizer over vendored ``smart_parser``.

Handles Persian/Arabic character folding, Persian/Arabic-Indic digits, ZWNJ normalization,
Persian electronics units (کیلو اهم -> kOhm, نانو فاراد -> nF, میکرو -> uF, پیکو -> pF,
ولت -> V, آمپر -> A, وات -> W, مگاهرتز -> MHz), component nouns (مقاومت, خازن, سلف,
رگولاتور, ماسفت, دیود, ترانزیستور, آی سی), and package tokens (اس ام دی -> SMD, دیپ -> DIP,
0402/0603/SOT-23/QFN/SOIC/TSSOP), then feeds the normalized query into the pinned
``pcbparts-mcp`` ``smart_parser.parse_smart_query``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ._upstream.smart_parser import ParsedQuery, parse_smart_query

# Arabic -> Persian letter folding & Persian/Arabic-Indic digits -> ASCII
_CHAR_TRANS = str.maketrans({
    "ي": "ی",
    "ى": "ی",
    "ئ": "ی",
    "ك": "ک",
    "ة": "ه",
    "ۀ": "ه",
    "ؤ": "و",
    "إ": "ا",
    "أ": "ا",
    "ٱ": "ا",
    "۰": "0",
    "۱": "1",
    "۲": "2",
    "۳": "3",
    "۴": "4",
    "۵": "5",
    "۶": "6",
    "۷": "7",
    "۸": "8",
    "۹": "9",
    "٠": "0",
    "١": "1",
    "٢": "2",
    "٣": "3",
    "٤": "4",
    "٥": "5",
    "٦": "6",
    "٧": "7",
    "٨": "8",
    "٩": "9",
    "٫": ".",
    "٬": ",",
    "،": " ",
    "؛": " ",
    "×": "x",
    "µ": "u",
    "μ": "u",
    "Ω": "Ohm",
    "Ω": "Ohm",
    "\u200c": " ",  # ZWNJ -> space for consistent tokenization
    "\u200d": " ",  # ZWJ
    "\u00a0": " ",  # NBSP
    "\u0640": "",   # Tatweel / kashida
})

_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
_MULTI_SPACE_RE = re.compile(r"\s+")

# Multi-word & single-word Persian electronics unit replacements applied after digit/char folding.
# Ordered longest-phrase first so e.g. "میکرو هانری" beats bare "میکرو".
_NUM = r"(\d+(?:\.\d+)?)"

_NUMERIC_UNIT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Resistance
    (re.compile(rf"{_NUM}\s*(?:مگا\s*اهم|مگااهم|مگا\s*اوهم)", re.IGNORECASE), r"\1MOhm"),
    (re.compile(rf"{_NUM}\s*(?:کیلو\s*اهم|کیلواهم|کیلو\s*اوهم|کیلو)(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1kOhm"),
    (re.compile(rf"{_NUM}\s*(?:میلی\s*اهم|میلیاهم)", re.IGNORECASE), r"\1mOhm"),
    (re.compile(rf"{_NUM}\s*(?:اهم|اوهم)(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1Ohm"),
    # Inductance (MUST precede bare nano/micro capacitance shorthand)
    (re.compile(rf"{_NUM}\s*(?:میلی\s*هانری|میلی\s*هنری|میلیهانری)", re.IGNORECASE), r"\1mH"),
    (re.compile(rf"{_NUM}\s*(?:میکرو\s*هانری|میکرو\s*هنری|میکروهانری)", re.IGNORECASE), r"\1uH"),
    (re.compile(rf"{_NUM}\s*(?:نانو\s*هانری|نانو\s*هنری|نانوهانری)", re.IGNORECASE), r"\1nH"),
    (re.compile(rf"{_NUM}\s*(?:هانری|هنری)(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1H"),
    # Capacitance (explicit + Iranian colloquial shorthand: "100 نانو" -> 100nF, "10 میکرو" -> 10uF, "22 پیکو" -> 22pF)
    (re.compile(rf"{_NUM}\s*(?:میلی\s*فاراد|میلیفاراد)", re.IGNORECASE), r"\1mF"),
    (re.compile(rf"{_NUM}\s*(?:میکرو\s*فاراد|میکروفاراد|میکرو)(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1uF"),
    (re.compile(rf"{_NUM}\s*(?:نانو\s*فاراد|نانوفاراد|نانو)(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1nF"),
    (re.compile(rf"{_NUM}\s*(?:پیکو\s*فاراد|پیکوفاراد|پیکو)(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1pF"),
    (re.compile(rf"{_NUM}\s*فاراد(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1F"),
    # Voltage
    (re.compile(rf"{_NUM}\s*(?:کیلو\s*ولت|کیلوولت)", re.IGNORECASE), r"\1kV"),
    (re.compile(rf"{_NUM}\s*(?:میلی\s*ولت|میلیولت)", re.IGNORECASE), r"\1mV"),
    (re.compile(rf"{_NUM}\s*(?:ولتی|ولت)(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1V"),
    # Current
    (re.compile(rf"{_NUM}\s*(?:میلی\s*آمپر|میلی\s*امپر|میلیآمپر)", re.IGNORECASE), r"\1mA"),
    (re.compile(rf"{_NUM}\s*(?:میکرو\s*آمپر|میکرو\s*امپر)", re.IGNORECASE), r"\1uA"),
    (re.compile(rf"{_NUM}\s*(?:آمپری|امپری|آمپر|امپر)(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1A"),
    # Power
    (re.compile(rf"{_NUM}\s*(?:میلی\s*وات|میلیوات)", re.IGNORECASE), r"\1mW"),
    (re.compile(rf"{_NUM}\s*(?:واتی|وات)(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1W"),
    # Frequency
    (re.compile(rf"{_NUM}\s*(?:گیگا\s*هرتز|گیگاهرتز)", re.IGNORECASE), r"\1GHz"),
    (re.compile(rf"{_NUM}\s*(?:مگا\s*هرتز|مگاهرتز)", re.IGNORECASE), r"\1MHz"),
    (re.compile(rf"{_NUM}\s*(?:کیلو\s*هرتز|کیلوهرتز)", re.IGNORECASE), r"\1kHz"),
    (re.compile(rf"{_NUM}\s*هرتز(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1Hz"),
    # Tolerance
    (re.compile(rf"{_NUM}\s*درصد(?=\s|$|[,\-\)])", re.IGNORECASE), r"\1%"),
)

# Standalone Persian vocabulary -> English electronics terms (longest-phrase first)
_PHRASE_MAP: tuple[tuple[str, str], ...] = (
    # Capacitors & types
    ("خازن سرامیکی", "ceramic capacitor"),
    ("خازن الکترولیتی", "electrolytic capacitor"),
    ("خازن الکترولیت", "electrolytic capacitor"),
    ("خازن تانتالیوم", "tantalum capacitor"),
    ("خازن تانتالوم", "tantalum capacitor"),
    ("خازن پلی استر", "film capacitor"),
    ("خازن عدسی", "ceramic capacitor"),
    ("خازن", "capacitor"),
    # Resistors
    ("مقاومت آجری", "power resistor"),
    ("مقاومت سیمی", "wirewound resistor"),
    ("مقاومت متغیر", "potentiometer"),
    ("پتانسیومتر", "potentiometer"),
    ("مقاومت", "resistor"),
    # Inductors & magnetics
    ("فریت بید", "ferrite bead"),
    ("سلف قدرت", "power inductor"),
    ("سلف", "inductor"),
    ("چوک", "choke inductor"),
    # Diodes
    ("دیود شاتکی", "schottky diode"),
    ("دیود زنر", "zener diode"),
    ("دیود محافظ", "tvs diode"),
    ("دیود تی وی اس", "tvs diode"),
    ("دیود نورانی", "LED"),
    ("ال ای دی", "LED"),
    ("شاتکی", "schottky"),
    ("زنر", "zener"),
    ("دیود", "diode"),
    # Power & regulators
    ("تثبیت کننده ولتاژ", "LDO regulator"),
    ("رگولاتور ولتاژ", "LDO regulator"),
    ("رگولاتور خطی", "LDO regulator"),
    ("رگولاتور", "LDO regulator"),
    ("مبدل باک", "buck converter"),
    ("مبدل بوست", "boost converter"),
    # Transistors & FETs
    ("ماسفت کانال n", "n-channel mosfet"),
    ("ماسفت کانال p", "p-channel mosfet"),
    ("ماسفت", "mosfet"),
    ("مازفت", "mosfet"),
    ("ترانزیستور", "transistor"),
    # ICs & crystals
    ("میکروکنترلر", "MCU"),
    ("میکرو کنترلر", "MCU"),
    ("اپ امپ", "opamp"),
    ("آپ امپ", "opamp"),
    ("تقویت کننده عملیاتی", "opamp"),
    ("آی سی", "IC"),
    ("ای سی", "IC"),
    ("کریستال اسیلاتور", "oscillator"),
    ("اسیلاتور", "oscillator"),
    ("کریستال", "crystal"),
    # Electromechanical & protection
    ("پین هدر", "pin header"),
    ("کانکتور", "connector"),
    ("سوکت", "socket"),
    ("میکروسوییچ", "tactile switch"),
    ("کلید فشاری", "tactile switch"),
    ("سوییچ", "switch"),
    ("فیوز", "fuse"),
    ("وریستور", "varistor"),
    ("سنسور دما", "temperature sensor"),
    ("سنسور", "sensor"),
    # Mounting & packages
    ("نصب سطحی", "SMD"),
    ("اس ام دی", "SMD"),
    ("ترو هول", "through hole"),
    ("سوراخکاری", "through hole"),
    ("دیپ", "DIP"),
    ("پکیج", " "),
    ("بسته بندی", " "),
    # Standalone unit leftovers (without preceding number)
    ("کیلو اهم", "kOhm"),
    ("کیلواهم", "kOhm"),
    ("مگا اهم", "MOhm"),
    ("اهم", "Ohm"),
    ("نانو فاراد", "nF"),
    ("میکرو فاراد", "uF"),
    ("پیکو فاراد", "pF"),
    ("میکرو هانری", "uH"),
    ("میلی هانری", "mH"),
    ("ولتی", "V"),
    ("ولت", "V"),
    ("آمپر", "A"),
    ("امپر", "A"),
    ("وات", "W"),
    ("درصد", "%"),
)

# Common English MPN-like tokens (alphanumeric with at least one letter and one digit, len>=4)
_MPN_TOKEN_RE = re.compile(r"\b([A-Za-z]{2,}[0-9][A-Za-z0-9\-/\.]{1,}|[0-9]+[A-Za-z]{2,}[0-9A-Za-z\-]*)\b")
_PURE_PACKAGE_TOKENS = frozenset({
    "0201", "0402", "0603", "0805", "1206", "1210", "2010", "2512",
    "sot23", "sot-23", "sot-23-3", "sot-23-5", "sot-23-6", "sot-223", "sot-89",
    "soic8", "soic-8", "soic16", "soic-16", "sop-8", "sop8", "tssop-8", "tssop-16",
    "qfn", "qfn-16", "qfn-24", "qfn-32", "qfn-48", "lqfp-48", "lqfp-64", "dip-8", "to-220", "to-252",
    "sod-123", "sod-323", "sma", "smb", "smc", "smd", "dip",
})
_UNIT_VALUE_TOKEN_RE = re.compile(
    r"^\d+(?:\.\d+)?(?:[munpkmg]?ohm|[munp]?f|[mun]?h|[km]?v|[mu]?a|[mk]?w|[kmg]?hz|%|r|k|m)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BilingualParsedQuery:
    """Normalized Persian/English query paired with vendored ``smart_parser.ParsedQuery``."""

    original: str
    normalized_persian: str
    english_query: str
    persian_detected: bool
    parsed: ParsedQuery
    mpn_candidates: list[str] = field(default_factory=list)
    search_tokens: list[str] = field(default_factory=list)
    package_hint: str | None = None
    value_hints: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "original": self.original,
            "normalized_persian": self.normalized_persian,
            "english_query": self.english_query,
            "persian_detected": self.persian_detected,
            "subcategory": self.parsed.subcategory,
            "package": self.parsed.package or self.package_hint,
            "model_number": self.parsed.model_number,
            "mounting_type": self.parsed.mounting_type,
            "spec_filters": [
                {"name": sf.name, "operator": sf.operator, "value": sf.value}
                for sf in self.parsed.spec_filters
            ],
            "mpn_candidates": list(self.mpn_candidates),
            "search_tokens": list(self.search_tokens),
            "value_hints": list(self.value_hints),
        }


def normalize_persian_text(text: str) -> str:
    """Fold Arabic/Persian variants, digits, ZWNJ, and punctuation into canonical form."""
    if not text:
        return ""
    s = text.translate(_CHAR_TRANS)
    # Collapse repeated whitespace cleanly
    return _MULTI_SPACE_RE.sub(" ", s).strip()


def translate_persian_to_english(text: str) -> str:
    """Translate Persian electronics units, types, and packages into English parametric syntax."""
    s = normalize_persian_text(text)
    if not s:
        return ""

    # 1. Numeric + Persian unit phrases first (e.g. "10 کیلو اهم" -> "10kOhm", "100 نانو" -> "100nF")
    for pattern, repl in _NUMERIC_UNIT_PATTERNS:
        s = pattern.sub(repl, s)

    # 2. Component nouns, packages, and remaining unit words
    for fa, en in _PHRASE_MAP:
        if fa in s:
            s = s.replace(fa, f" {en} ")

    # Normalize bare alef-madda only if still present in leftover Persian words
    s = s.replace("آ", "ا")

    # Clean up redundant spaces and join separated package forms like "SOT 23" -> "SOT-23"
    s = re.sub(r"\b(SOT|SOD|SOIC|SOP|TSSOP|SSOP|MSOP|QFN|QFP|LQFP|TQFP|DFN|DIP|TO)\s+(\d+(?:-\d+)?)\b", r"\1-\2", s, flags=re.IGNORECASE)
    return _MULTI_SPACE_RE.sub(" ", s).strip()


def parse_bilingual_query(query: str) -> BilingualParsedQuery:
    """Normalize a Persian, English, or mixed electronics query and parse it via ``smart_parser``."""
    raw = (query or "").strip()
    persian_detected = bool(_PERSIAN_CHAR_RE.search(raw))
    norm_fa = normalize_persian_text(raw)
    english = translate_persian_to_english(raw)

    # Strip any remaining untranslated Persian words before handing to English smart_parser
    # (while keeping them in normalized_persian for Persian FTS5 slug search).
    english_for_parser = _MULTI_SPACE_RE.sub(" ", _PERSIAN_CHAR_RE.sub(" ", english)).strip()
    parsed = parse_smart_query(english_for_parser or english)

    # Extract value hints & MPN candidates cleanly (excluding package codes & value+unit tokens)
    value_hints: list[str] = []
    for item in parsed.detected.get("values", []) or []:
        if isinstance(item, dict) and item.get("normalized"):
            value_hints.append(str(item["normalized"]))

    mpn_candidates: list[str] = []
    if parsed.model_number:
        mpn_candidates.append(parsed.model_number)
    for m in _MPN_TOKEN_RE.finditer(english_for_parser):
        tok = m.group(1)
        low = tok.lower()
        if low in _PURE_PACKAGE_TOKENS:
            continue
        if _UNIT_VALUE_TOKEN_RE.match(tok):
            continue
        if tok not in mpn_candidates:
            mpn_candidates.append(tok)

    # Build deduplicated bilingual search tokens useful for Iran FTS5 slug matching
    tokens: list[str] = []
    seen: set[str] = set()
    for source_text in (english_for_parser, norm_fa):
        for tok in re.findall(r"[A-Za-z0-9\.\-\+%_]+|[\u0600-\u06FF]+", source_text):
            low = tok.lower()
            if len(low) < 2 and not low.isdigit():
                continue
            if low not in seen:
                seen.add(low)
                tokens.append(tok)

    package_hint = parsed.package
    if not package_hint:
        for tok in re.findall(r"[A-Za-z0-9\-]+", english_for_parser):
            if tok.lower() in _PURE_PACKAGE_TOKENS and tok.lower() not in ("smd", "dip"):
                package_hint = tok.upper()
                break

    return BilingualParsedQuery(
        original=raw,
        normalized_persian=norm_fa,
        english_query=english_for_parser or english,
        persian_detected=persian_detected,
        parsed=parsed,
        mpn_candidates=mpn_candidates,
        search_tokens=tokens,
        package_hint=package_hint,
        value_hints=value_hints,
    )
