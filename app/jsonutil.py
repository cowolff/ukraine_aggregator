"""JSON on the standard library, with the behaviour the code relied on from orjson.

orjson was dropped in December 2026: every release from 3.10.6 to 3.13.0 (the newest) has
memory-safety bugs reachable from untrusted data that upstream has not fixed: out-of-bounds and
heap writes in ``dumps()`` (CVE-2026-120506, CVE-2026-111186) and key confusion and a
use-after-free in ``loads()`` (CVE-2026-111182, CVE-2026-111189). Upstream feeds, LLM replies and
every API response pass through here, so the dependency is gone rather than pinned.

What carries over from orjson:

* ``dumps`` returns compact UTF-8 bytes (no ASCII escaping), writes datetime/date/time as ISO 8601,
  UUIDs as strings, enums as their value and dataclasses as objects, and NaN/±Infinity as ``null``.
  ``non_str_keys=True`` also accepts the dict keys ``OPT_NON_STR_KEYS`` did (dates, UUIDs, enums).
* ``loads`` takes str or bytes and raises ``JSONDecodeError`` (a ``ValueError``) for what orjson
  rejected: invalid UTF-8, lone surrogates and the NaN/Infinity literals.

The standard-library encoder is several times slower than orjson. API payloads are cached in
Redis, so it only runs on a cache miss.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import enum
import json
import math
import re
import uuid
from typing import Any

JSONDecodeError = json.JSONDecodeError


def _default(obj: Any) -> Any:
    """Types orjson serialized natively, in orjson's format."""
    if isinstance(obj, (dt.datetime, dt.date, dt.time)):
        return obj.isoformat()
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, enum.Enum):
        return obj.value
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    raise TypeError(f"Type is not JSON serializable: {type(obj).__name__}")


_ENCODER = json.JSONEncoder(
    default=_default, ensure_ascii=False, separators=(",", ":"), allow_nan=False
)


def _key(key: Any) -> Any:
    if isinstance(key, (str, int, float)) or key is None:  # the encoder handles these (bool is int)
        return key
    return _default(key)


def _normalize(obj: Any, non_str_keys: bool) -> Any:
    """Slow path: NaN/±Infinity become None, as orjson wrote them, and keys become encodable."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, (str, int)) or obj is None:
        return obj
    if isinstance(obj, dict):
        return {
            (_key(k) if non_str_keys else k): _normalize(v, non_str_keys) for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [_normalize(v, non_str_keys) for v in obj]
    return _normalize(_default(obj), non_str_keys)


def dumps(obj: Any, *, non_str_keys: bool = False) -> bytes:
    """Compact UTF-8 JSON bytes, as ``orjson.dumps`` produced them."""
    try:
        return _ENCODER.encode(obj).encode("utf-8")
    except UnicodeError:
        raise  # a lone surrogate in a string: orjson refused those too
    except ValueError:
        pass  # NaN or ±Infinity somewhere
    except TypeError:
        if not non_str_keys:
            raise
    return _ENCODER.encode(_normalize(obj, non_str_keys)).encode("utf-8")


def _reject_constant(name: str) -> Any:
    raise JSONDecodeError(f"{name} is not valid JSON", name, 0)


# A \uD800-\uDFFF escape: a surrogate pair is fine, a lone half is not (and Postgres rejects it).
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89abcdefABCDEF]")


def loads(data: str | bytes | bytearray | memoryview) -> Any:
    """Parse JSON from str or UTF-8 bytes; malformed input raises ``JSONDecodeError``."""
    if isinstance(data, (bytes, bytearray, memoryview)):
        try:
            text = bytes(data).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise JSONDecodeError(f"invalid UTF-8 ({exc.reason})", "", exc.start) from exc
    else:
        text = data
    if text.startswith("\ufeff"):
        text = text[1:]
    obj = json.loads(text, parse_constant=_reject_constant)
    if _SURROGATE_ESCAPE.search(text):
        try:
            _ENCODER.encode(_normalize(obj, False)).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise JSONDecodeError("lone surrogate in string", "", 0) from exc
    return obj
