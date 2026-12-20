"""Name-based employee nationality grouping rules.

This module implements the business rule requested for the Telephone
Allowance System. It is a practical reporting classification, not independent
proof of a person's legal nationality.
"""

from __future__ import annotations

import re
import unicodedata


# Recognized romanized Chinese names that do not contain Chinese ideographs.
# Add further verified romanized names here as the company identifies them.
RECOGNIZED_ROMANIZED_CHINESE_NAMES = {
    "guan zhi hui",
}


def contains_chinese_characters(value: str) -> bool:
    """Return True if the value contains a Han/CJK ideograph."""
    for character in str(value or ""):
        character_name = unicodedata.name(character, "")
        if character_name.startswith((
            "CJK UNIFIED IDEOGRAPH",
            "CJK COMPATIBILITY IDEOGRAPH",
        )):
            return True
    return False


def _normalised_latin_tokens(value: str) -> list[str]:
    """Normalize case, spacing and punctuation for romanized-name matching."""
    normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.findall(r"[a-z]+", normalized)


def is_recognized_romanized_chinese_name(value: str) -> bool:
    """Match a configured romanized Chinese name as a complete token phrase."""
    tokens = _normalised_latin_tokens(value)
    for known_name in RECOGNIZED_ROMANIZED_CHINESE_NAMES:
        known_tokens = _normalised_latin_tokens(known_name)
        if not known_tokens:
            continue
        width = len(known_tokens)
        if any(tokens[index:index + width] == known_tokens
               for index in range(len(tokens) - width + 1)):
            return True
    return False


def classify_nationality(full_name: str | None) -> str:
    """Return CHINESE for Han names/known romanized names, GHANAIAN otherwise."""
    name = str(full_name or "").strip()
    if contains_chinese_characters(name):
        return "CHINESE"
    if is_recognized_romanized_chinese_name(name):
        return "CHINESE"
    return "GHANAIAN"
