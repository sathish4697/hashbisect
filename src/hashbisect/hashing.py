"""The one hash function both engines call as the scalar UDF ``rowhash``."""

from __future__ import annotations

import hashlib

HASH_BITS = 40


def rowhash(text: str | None) -> int | None:
    """First 40 bits of md5(utf-8 text) as a non-negative integer.

    Forty bits keep the sum of hashes over any realistic segment well inside a signed 64-bit
    integer (about 8 million rows per segment before SQLite's SUM could overflow) while making an
    accidental collision between two different rows about 1 in 10^12.
    """
    if text is None:
        return None
    return int(hashlib.md5(text.encode("utf-8")).hexdigest()[: HASH_BITS // 4], 16)
