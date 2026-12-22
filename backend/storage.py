"""Durable JSON storage for app state (strategies, universes, ranking systems, settings,
perturbation jobs, factor cache).

Cloud Run instances have ephemeral, per-instance filesystems: writing JSON files to the
container disk loses data on cold starts and diverges between instances. Resolution order:

  1. GCS_BUCKET set   → state lives as `<name>.json` objects in that bucket (Cloud Run).
  2. STATE_DIR set    → state lives as files in that directory (docker-compose volume).
  3. otherwise        → files next to this module (local development; gitignored).

Hardened with:
  - Strict storage-key validation (`^[a-zA-Z0-9_-]{1,128}$`)
  - Per-key locking (large downloads no longer stall unrelated config endpoints)
  - Direct GCS download catching NotFound (eliminates extra `blob.exists()` RTT)
  - Short TTL process-local read cache (reduces redundant GCS reads during sweeps)
  - Optimistic concurrency via GCS `if_generation_match` in `update_json()`
  - Atomic 0600 local writes via tempfile + os.replace
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path
from time import monotonic
from typing import Any, Callable

log = logging.getLogger(__name__)

_LOCAL_DIR = Path(os.environ.get("STATE_DIR") or Path(__file__).parent)
_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")

_META_LOCK = threading.Lock()
_KEY_LOCKS: dict[str, threading.RLock] = {}

_GCS_BUCKET = os.environ.get("GCS_BUCKET", "").strip()
_gcs_bucket_handle = None

_CACHE_TTL_SEC = 30.0
# name -> (expires_at_monotonic, deep_copy_source_data)
_READ_CACHE: dict[str, tuple[float, Any]] = {}


def _validate_key(name: str) -> str:
    if not isinstance(name, str) or not _KEY_RE.fullmatch(name):
        raise ValueError(f"Invalid storage key: {name!r}")
    return name


def _key_lock(name: str) -> threading.RLock:
    with _META_LOCK:
        lk = _KEY_LOCKS.get(name)
        if lk is None:
            lk = threading.RLock()
            _KEY_LOCKS[name] = lk
        return lk


def _bucket():
    global _gcs_bucket_handle
    if _gcs_bucket_handle is None:
        with _META_LOCK:
            if _gcs_bucket_handle is None:
                from google.cloud import storage as gcs
                _gcs_bucket_handle = gcs.Client().bucket(_GCS_BUCKET)
    return _gcs_bucket_handle


def _encode_json(data: Any, compact: bool = False) -> str:
    if compact:
        return json.dumps(data, separators=(",", ":"))
    return json.dumps(data, indent=2)


def _atomic_write_local(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _cache_set(name: str, data: Any) -> None:
    _READ_CACHE[name] = (monotonic() + _CACHE_TTL_SEC, copy.deepcopy(data))


def _cache_get(name: str) -> tuple[bool, Any]:
    hit = _READ_CACHE.get(name)
    if hit is not None and monotonic() < hit[0]:
        return True, copy.deepcopy(hit[1])
    return False, None


def clear_cache(name: str | None = None) -> None:
    if name is None:
        _READ_CACHE.clear()
    else:
        _READ_CACHE.pop(name, None)


def _load_raw_gcs(name: str) -> tuple[bool, Any, int]:
    """Return (exists, parsed_data, generation). Raises on non-NotFound errors."""
    from google.api_core.exceptions import NotFound

    blob = _bucket().blob(f"{name}.json")
    try:
        text = blob.download_as_text()
        gen = int(blob.generation or 0)
        return True, json.loads(text), gen
    except NotFound:
        return False, None, 0


def load_json(name: str, default: Any, *, use_cache: bool = True) -> Any:
    """Load `<name>.json` from GCS (if configured) or the local state directory.

    A *missing* object/file returns a copy of `default`. A read/parse *failure*
    on GCS is raised rather than swallowed.
    """
    _validate_key(name)
    lk = _key_lock(name)
    with lk:
        if use_cache:
            found, cached = _cache_get(name)
            if found:
                return cached

        if _GCS_BUCKET:
            exists, data, _ = _load_raw_gcs(name)
            if not exists:
                return copy.deepcopy(default)
            _cache_set(name, data)
            return copy.deepcopy(data)

        path = _LOCAL_DIR / f"{name}.json"
        if not path.is_file():
            return copy.deepcopy(default)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            _cache_set(name, data)
            return copy.deepcopy(data)
        except (OSError, ValueError):
            log.exception("Failed to read local state file %s; using default", path)
            return copy.deepcopy(default)


def save_json(name: str, data: Any, *, compact: bool | None = None) -> None:
    """Persist `<name>.json` to GCS (compact by default) or atomically to local state directory."""
    _validate_key(name)
    use_compact = bool(_GCS_BUCKET) if compact is None else compact
    text = _encode_json(data, compact=use_compact)
    lk = _key_lock(name)
    with lk:
        if _GCS_BUCKET:
            blob = _bucket().blob(f"{name}.json")
            blob.upload_from_string(text, content_type="application/json")
        else:
            _atomic_write_local(_LOCAL_DIR / f"{name}.json", text)
        _cache_set(name, data)


def update_json(
    name: str,
    default: Any,
    updater: Callable[[Any], Any],
    *,
    compact: bool | None = None,
    max_retries: int = 5,
) -> Any:
    """Atomic read-modify-write with GCS `if_generation_match` optimistic locking."""
    _validate_key(name)
    use_compact = bool(_GCS_BUCKET) if compact is None else compact
    lk = _key_lock(name)
    with lk:
        if _GCS_BUCKET:
            from google.api_core.exceptions import PreconditionFailed

            for attempt in range(max_retries):
                exists, cur, gen = _load_raw_gcs(name)
                base = cur if exists else copy.deepcopy(default)
                updated = updater(base)
                text = _encode_json(updated, compact=use_compact)
                blob = _bucket().blob(f"{name}.json")
                try:
                    blob.upload_from_string(
                        text,
                        content_type="application/json",
                        if_generation_match=gen,
                    )
                    _cache_set(name, updated)
                    return copy.deepcopy(updated)
                except PreconditionFailed:
                    if attempt == max_retries - 1:
                        raise
                    log.warning("GCS generation conflict on %s.json (retry %d/%d)", name, attempt + 1, max_retries)
            raise RuntimeError(f"Failed to update {name}.json after {max_retries} retries")

        # Local mode: protected by per-key lock + atomic replace
        cur = load_json(name, default, use_cache=False)
        updated = updater(cur)
        _atomic_write_local(_LOCAL_DIR / f"{name}.json", _encode_json(updated, compact=use_compact))
        _cache_set(name, updated)
        return copy.deepcopy(updated)
