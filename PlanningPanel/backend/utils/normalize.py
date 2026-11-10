"""
Data normalization utilities for cleaning Excel-imported fields.

Full-width characters are mapped to half-width using Unicode code-point
offsets — no hand-written per-character tables.
"""

from typing import Optional


def _full_to_half_char(c: str) -> str:
    """Map a single full-width character to its half-width counterpart.

    The full-width ASCII block U+FF01–U+FF5E maps to half-width U+0021–U+007E
    with offset 0xFEE0. Text punctuation retains the legacy mapping; matching
    keys below delegate to the stricter exchange contract.
    """
    code = ord(c)
    if code == 0x3000:          # Full-width space (　) → regular space
        return chr(0x0020)
    if code == 0x3002:          # Legacy text punctuation, never matching keys
        return chr(0x002E)
    if 0xFF01 <= code <= 0xFF5E:  # Full-width ASCII block
        return chr(code - 0xFEE0)
    return c


def _is_fullwidth_alnum(c: str) -> bool:
    """Return True when *c* is a full-width digit or letter."""
    code = ord(c)
    return (
        0xFF10 <= code <= 0xFF19    # ０-９
        or 0xFF21 <= code <= 0xFF3A  # Ａ-Ｚ
        or 0xFF41 <= code <= 0xFF5A  # ａ-ｚ
    )


def _normalize_fullwidth(s: str, *, convert_alnum: bool) -> str:
    """Convert full-width characters to half-width in *s*.

    When *convert_alnum* is False full-width digits and letters are left
    untouched (used by ``normalize_text``).
    """
    if convert_alnum:
        return ''.join(_full_to_half_char(c) for c in s)
    return ''.join(
        _full_to_half_char(c) if not _is_fullwidth_alnum(c) else c
        for c in s
    )


def normalize_key(s: Optional[str]) -> Optional[str]:
    """Normalize a key-type field (*drawing_no*, *task_no*, *part_no* …).

    Applies, in order:
    Remove Unicode whitespace and map only full-width ASCII. Chinese full
    stops and compatibility symbols stay distinct; no NFKC or truncation.

    Returns *None* when *s* is ``None``.
    """
    if s is None:
        return None
    from backend.exchange_v1 import normalize_key as contract_key
    return contract_key(s)


def normalize_text(s: Optional[str]) -> Optional[str]:
    """Keep display text, including punctuation; derive matching keys separately."""
    return s
