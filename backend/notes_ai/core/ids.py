"""UUIDv7 (RFC 9562) generation. Postgres 17 has no native uuidv7(), so ids are made here."""

import os
import threading
import time
import uuid

_lock = threading.Lock()
_last_ms = 0
_last_rand_a = 0


def uuid7() -> uuid.UUID:
    """Time-ordered UUID: 48-bit unix ms, 12-bit counter-seeded rand_a, 62 random bits.

    Within one millisecond rand_a is incremented, so ids from one process stay monotonic.
    """
    global _last_ms, _last_rand_a
    with _lock:
        ms = time.time_ns() // 1_000_000
        if ms <= _last_ms:
            ms = _last_ms
            rand_a = _last_rand_a + 1
            if rand_a > 0xFFF:
                ms += 1
                rand_a = int.from_bytes(os.urandom(2)) & 0x7FF
        else:
            rand_a = int.from_bytes(os.urandom(2)) & 0x7FF
        _last_ms, _last_rand_a = ms, rand_a

    rand_b = int.from_bytes(os.urandom(8)) & ((1 << 62) - 1)
    value = (ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76
    value |= rand_a << 64
    value |= 0b10 << 62
    value |= rand_b
    return uuid.UUID(int=value)
