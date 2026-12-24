"""Use the same device identifier at registration, handshake and in REST paths."""

import re

DEVICE_PATTERN = r"^[^\s/\\?#\x00-\x1f\x7f]+$"


def valid_device_id(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 128 and value not in (".", "..")
            and value.isprintable() and bool(re.fullmatch(DEVICE_PATTERN, value)))
