"""Logical clipboard limits, independent of physical transport frames."""

import math

from internal.clipboard.format import ContentType

MIB = 1024 * 1024
LEGACY_MAX_CLIPBOARD_BYTES = 10 * MIB
MAX_CLIPBOARD_SYNC_MB = 64.0
MAX_CLIPBOARD_BYTES = int(MAX_CLIPBOARD_SYNC_MB * MIB)
DEFAULT_MAX_CLIPBOARD_SYNC_MB = 10.0
MIN_MAX_CLIPBOARD_SYNC_MB = 1.0
_ENCODED_METADATA_BYTES = 64 * 1024


def clipboard_limit_bytes(megabytes: float) -> int:
    if isinstance(megabytes, bool):
        raise ValueError("clipboard limit must be between 1 and 64 MiB")
    value = float(megabytes)
    if not math.isfinite(value) or not MIN_MAX_CLIPBOARD_SYNC_MB <= value <= MAX_CLIPBOARD_SYNC_MB:
        raise ValueError("clipboard limit must be between 1 and 64 MiB")
    return int(value * MIB)


def encoded_clipboard_limit(content_bytes: int) -> int:
    return 4 * ((int(content_bytes) + 2) // 3) + _ENCODED_METADATA_BYTES


def configured_clipboard_limit(config) -> int:
    try:
        return clipboard_limit_bytes(
            getattr(config, "max_clipboard_sync_mb", DEFAULT_MAX_CLIPBOARD_SYNC_MB)
        )
    except (TypeError, ValueError):
        return int(DEFAULT_MAX_CLIPBOARD_SYNC_MB * MIB)


def peer_clipboard_limit(value: object) -> int:
    if isinstance(value, bool) or value is None:
        return LEGACY_MAX_CLIPBOARD_BYTES
    try:
        limit = int(value)
    except (TypeError, ValueError, OverflowError):
        return LEGACY_MAX_CLIPBOARD_BYTES
    if isinstance(value, float) and value != limit:
        return LEGACY_MAX_CLIPBOARD_BYTES
    if limit < MIB:
        return LEGACY_MAX_CLIPBOARD_BYTES
    return min(limit, MAX_CLIPBOARD_BYTES)


def non_file_content_bytes(content) -> int:
    return sum(
        len(data)
        for content_type, data in (getattr(content, "types", {}) or {}).items()
        if content_type not in (ContentType.FILE, ContentType.FILE_REMOTE)
    )
