"""Deterministic hashing for receipts.

Receipt re-run validates by hash, so input/output serialization MUST be
stable across runs. We use SHA-256 over JSON with sorted keys; floats are
rendered with Python's default ``repr`` (deterministic within a Python
version, which is the reproducibility scope receipts target).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, is_dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel


def stable_hash(obj: Any) -> str:
    """SHA-256 of a JSON-canonicalized representation of ``obj``."""
    serialized = json.dumps(_to_json_safe(obj), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _to_json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, BaseModel):
        return _to_json_safe(obj.model_dump(mode="json"))
    if is_dataclass(obj) and not isinstance(obj, type):
        return _to_json_safe(asdict(obj))
    if isinstance(obj, dict):
        return {str(k): _to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_to_json_safe(v) for v in obj]
    # Fallback: stringify. Loses structure but is stable for representable values.
    return str(obj)
