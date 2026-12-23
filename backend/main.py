from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Union
from urllib.parse import urlparse

import anyio
import numpy as np
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

import auth
import factors
import pbo
import storage
import survival

# Anchor .env to this file's directory so uvicorn can be started from any cwd.
# In cloud mode, never let a stale .env override Cloud Run environment/secrets.
load_dotenv(Path(__file__).parent / ".env", override=not auth.is_cloud_mode())

P123_API_ID = os.environ.get("P123_API_ID", "")
P123_API_KEY = os.environ.get("P123_API_KEY", "")
P123_BASE_URL = "https://api.portfolio123.com"
# Multi-decade Portfolio123 reruns can take 5-15 minutes synchronously.
P123_RERUN_TIMEOUT = max(60, int(os.environ.get("P123_RERUN_TIMEOUT", "900")))
P123_CONNECT_TIMEOUT = 15

# Live strategy trading-system edits are disabled by default as defense-in-depth.
ALLOW_LIVE_STRATEGY_EDITS = (
    os.environ.get("ALLOW_LIVE_STRATEGY_EDITS", "false").strip().lower() in ("1", "true", "yes")
)

IS_CLOUD = auth.is_cloud_mode()

log = logging.getLogger("p123-strategy-lab")

app = FastAPI(
    title="P123 Strategy Lab",
    docs_url=None if IS_CLOUD else "/docs",
    redoc_url=None if IS_CLOUD else "/redoc",
    openapi_url=None if IS_CLOUD else "/openapi.json",
)

app.add_middleware(GZipMiddleware, minimum_size=500)

_DEV_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"]
if not IS_CLOUD and os.environ.get("ENV") == "development":
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_DEV_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Content-Type", "X-Requested-With"],
    )

_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)


def _origin_matches(request: Request, origin: str) -> bool:
    if not auth.is_cloud_mode() and origin in _DEV_ORIGINS:
        return True
    try:
        parsed = urlparse(origin)
        if not parsed.netloc:
            return False
        host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").strip().lower()
        return parsed.netloc.lower() == host
    except Exception:
        return False


@app.middleware("http")
async def security_auth_csrf_middleware(request: Request, call_next):
    path = request.url.path

    # 1. Mandatory IAP JWT verification on all /api/* routes in cloud mode
    if path.startswith("/api/") and auth.is_cloud_mode():
        iap_jwt = request.headers.get("x-goog-iap-jwt-assertion")
        try:
            await anyio.to_thread.run_sync(auth.verify_iap_jwt, iap_jwt)
        except HTTPException as he:
            return JSONResponse(status_code=he.status_code, content={"detail": he.detail})

    # 2. CSRF defense-in-depth on mutating /api/* requests
    if path.startswith("/api/") and request.method in _MUTATING_METHODS:
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            if not (not auth.is_cloud_mode() and sec_fetch_site == "same-site"):
                log.warning("Blocked cross-site %s %s (Sec-Fetch-Site=%s)", request.method, path, sec_fetch_site)
                return JSONResponse(status_code=403, content={"detail": "Cross-site mutating request blocked."})

        origin = (request.headers.get("origin") or "").strip()
        if origin and not _origin_matches(request, origin):
            log.warning("Blocked mutating %s %s with mismatched Origin=%s", request.method, path, origin)
            return JSONResponse(status_code=403, content={"detail": "Origin mismatch on mutating request."})

        if request.headers.get("x-requested-with") != "fetch":
            log.warning("Blocked mutating %s %s missing X-Requested-With header", request.method, path)
            return JSONResponse(
                status_code=403,
                content={"detail": "Missing required X-Requested-With header on mutating request."},
            )

    response = await call_next(request)

    # 3. HTTP security headers
    response.headers["Content-Security-Policy"] = _CSP_POLICY
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
    if auth.is_cloud_mode():
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if path.startswith("/api/") and "cache-control" not in response.headers:
        response.headers["Cache-Control"] = "no-store"

    return response


@app.get("/health")
def health():
    return {"status": "ok"}


# ── P123 auth & pooled requests ───────────────────────────────────────────────
_TOKEN_CACHE: dict[str, Any] = {"token": None, "expiry": 0.0}
_P123_LOCK = threading.Lock()
_P123_HTTP = requests.Session()
_COMPUTE_SEM = threading.Semaphore(2)

# Last-seen quota info, harvested from every P123 response body (SharedResult).
QUOTA_STATE: dict[str, Any] = {"quotaRemaining": None, "lastCost": None, "updatedAt": None}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _invalidate_token() -> None:
    _TOKEN_CACHE["token"] = None
    _TOKEN_CACHE["expiry"] = 0.0


def _bearer_token() -> str:
    """Authenticate and return a fresh or cached Bearer token (caller holds _P123_LOCK)."""
    now = time.time()
    if _TOKEN_CACHE["token"] and _TOKEN_CACHE["expiry"] > now + 30:
        return _TOKEN_CACHE["token"]

    if not P123_API_ID or not P123_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="Portfolio123 credentials are not configured.",
        )
    try:
        r = _P123_HTTP.post(
            f"{P123_BASE_URL}/auth",
            json={"apiId": P123_API_ID, "apiKey": P123_API_KEY},
            timeout=30,
        )
    except requests.RequestException as e:
        log.error("Could not reach Portfolio123 auth endpoint: %s", e)
        raise HTTPException(status_code=502, detail="Could not reach Portfolio123.")
    if r.status_code in (400, 401, 403):
        raise HTTPException(
            status_code=502,
            detail="Portfolio123 rejected the API credentials. Check P123_API_ID / P123_API_KEY.",
        )
    if not r.ok:
        log.error("Portfolio123 auth failed (%s): %s", r.status_code, r.text[:200])
        raise HTTPException(status_code=502, detail=f"Portfolio123 auth failed (HTTP {r.status_code}).")
    token = r.text.strip()

    expires_in_sec = 3600
    try:
        expires_in_hdr = r.headers.get("X-Expires-In")
        if expires_in_hdr:
            expires_in_sec = int(expires_in_hdr)
    except Exception:
        pass

    _TOKEN_CACHE["token"] = token
    _TOKEN_CACHE["expiry"] = now + expires_in_sec
    return token


def _track_quota(data: Any) -> None:
    if isinstance(data, dict) and "quotaRemaining" in data:
        QUOTA_STATE["quotaRemaining"] = data.get("quotaRemaining")
        QUOTA_STATE["lastCost"] = data.get("cost")
        QUOTA_STATE["updatedAt"] = _utc_now_iso()


def _p123_request(
    method: str,
    endpoint: str,
    payload: Optional[dict] = None,
    params: Optional[dict] = None,
    timeout: Union[int, float, tuple[float, float]] = (P123_CONNECT_TIMEOUT, 120),
) -> Any:
    """Serialized, pooled P123 HTTP call with 401 token invalidation & single retry."""
    r = None
    read_timeout = timeout[1] if isinstance(timeout, tuple) else timeout
    with _P123_LOCK:
        for attempt in range(2):
            token = _bearer_token()
            try:
                r = _P123_HTTP.request(
                    method,
                    f"{P123_BASE_URL}{endpoint}",
                    headers={"Authorization": f"Bearer {token}"},
                    json=payload,
                    params=params,
                    timeout=timeout,
                )
            except requests.Timeout as e:
                log.error("Portfolio123 timeout (%ss) on %s %s: %s", read_timeout, method, endpoint, e)
                raise HTTPException(
                    status_code=504,
                    detail=(
                        f"Portfolio123 timed out after {int(read_timeout)}s while running this request. "
                        "Long date ranges or complex rules can exceed the server limit — try a shorter window or retry."
                    ),
                )
            except requests.RequestException as e:
                log.error("Portfolio123 request error on %s %s: %s", method, endpoint, e)
                raise HTTPException(status_code=502, detail="Could not reach Portfolio123.")

            if r.status_code == 401 and attempt == 0:
                log.warning("Portfolio123 returned 401 on %s — refreshing token and retrying once.", endpoint)
                _invalidate_token()
                continue
            break

    assert r is not None
    if not r.ok:
        detail = f"Portfolio123 API error (HTTP {r.status_code})"
        try:
            msg = r.json().get("message")
            if msg:
                detail = str(msg)[:300]
        except Exception:
            pass
        log.warning("Portfolio123 error %s on %s %s: %s", r.status_code, method, endpoint, r.text[:300])
        raise HTTPException(status_code=r.status_code, detail=detail)
    try:
        data = r.json()
    except Exception:
        return None
    _track_quota(data)
    return data


def p123_post(
    endpoint: str,
    payload: dict,
    timeout: Union[int, float, tuple[float, float]] = (P123_CONNECT_TIMEOUT, 120),
) -> Any:
    return _p123_request("POST", endpoint, payload=payload, timeout=timeout)


def p123_get(
    endpoint: str,
    params: Optional[dict] = None,
    timeout: Union[int, float, tuple[float, float]] = (P123_CONNECT_TIMEOUT, 120),
) -> Any:
    return _p123_request("GET", endpoint, params=params, timeout=timeout)


# ── Durable app state (GCS-backed on Cloud Run, local files in dev) ───────────

def _dedupe(items: list[dict], key) -> list[dict]:
    seen: set = set()
    out = []
    for it in items:
        k = key(it)
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out


def _load_strategies_list() -> list[dict]:
    strategies = storage.load_json("strategies", None)
    if strategies is None:
        sids = [sid.strip() for sid in os.environ.get("P123_STRATEGY_IDS", "").split(",") if sid.strip()]
        strategies = []
        for sid in sids:
            try:
                strategies.append({"id": int(sid), "name": f"Strategy {sid}"})
            except ValueError:
                pass
    return _dedupe(strategies, lambda s: s["id"])


def _save_strategies_list(strategies: list[dict]):
    storage.save_json("strategies", _dedupe(strategies, lambda s: s["id"]))


def _assert_registered_strategy(strategy_id: int) -> None:
    """Prevent arbitrary strategy-ID probing/modification (IDOR guard)."""
    registered = {int(s["id"]) for s in _load_strategies_list()}
    settings = _load_settings()
    for k in ("shadowSimId", "shadowSimIdStatic"):
        v = settings.get(k)
        if v:
            registered.add(int(v))
    if strategy_id not in registered:
        raise HTTPException(
            status_code=403,
            detail=f"Strategy {strategy_id} is not registered in this app. Add it via Manage Strategies first.",
        )


BUILTIN_UNIVERSES: list[dict] = [
    {"value": "SP1500", "label": "S&P 1500", "aliases": ["sp1500", "s&p 1500", "s&p1500", "ivv+ijh+ijr"]},
    {"value": "SP500", "label": "S&P 500", "aliases": ["sp500", "s&p 500", "s&p500", "s&p500 largecap (ivv)"]},
    {"value": "SP400", "label": "S&P 400 (Mid Cap)", "aliases": ["sp400", "s&p 400", "s&p400", "s&p400 midcap (ijh)"]},
    {"value": "SP600", "label": "S&P 600 (Small Cap)", "aliases": ["sp600", "s&p 600", "s&p600", "s&p600 smallcap (ijr)"]},
    {"value": "Prussell1000", "label": "Russell 1000", "aliases": ["prussell1000", "russell 1000", "russell1000"]},
    {"value": "Prussell2000", "label": "Russell 2000", "aliases": ["prussell2000", "russell 2000", "russell2000"]},
    {"value": "Prussell3000", "label": "Russell 3000", "aliases": ["prussell3000", "russell 3000", "russell3000"]},
    {"value": "DJIA", "label": "Dow Jones Industrial Average", "aliases": ["djia", "dow jones", "dow 30"]},
    {"value": "NASDAQ100", "label": "NASDAQ 100", "aliases": ["nasdaq100", "nasdaq 100", "nasdaq-100"]},
    {"value": "LargeCap", "label": "Large Cap", "aliases": ["largecap", "large cap"]},
    {"value": "MidCap", "label": "Mid Cap", "aliases": ["midcap", "mid cap"]},
    {"value": "SmallCap", "label": "Small Cap", "aliases": ["smallcap", "small cap"]},
    {"value": "MicroCap", "label": "Micro Cap", "aliases": ["microcap", "micro cap"]},
    {"value": "ALLSTOCKS", "label": "All Stocks", "aliases": ["allstocks", "all stocks", "all listed stocks", "all listed"]},
    {"value": "ALLFUND", "label": "All Fundamentals", "aliases": ["allfund", "all fundamentals"]},
    {"value": "NOOTC", "label": "No OTC (all exchange-listed)", "aliases": ["nootc", "no otc"]},
    {"value": "NYSE", "label": "NYSE", "aliases": ["nyse", "ny stock exchange", "new york stock exchange"]},
    {"value": "NASD", "label": "NASDAQ Exchange", "aliases": ["nasd", "nasdaq exchange"]},
    {"value": "NYSEMKT", "label": "NYSE American (AMEX)", "aliases": ["nysemkt", "nyse mkt", "amex", "nyse american"]},
    {"value": "OTC", "label": "OTC (Over The Counter)", "aliases": ["otc", "over the counter"]},
    {"value": "MasterLP", "label": "Master Limited Partnerships", "aliases": ["masterlp", "master limited partnerships", "mlp"]},
    {"value": "$ADR", "label": "ADRs (American Depositary Receipts)", "aliases": ["$adr", "adr", "american depositary receipt"]},
]

BUILTIN_UNIVERSE_UIDS: dict[int, str] = {
    19114: "SP500",
    23465: "LargeCap",
    43418: "ALLSTOCKS",
}

DEFAULT_UNIVERSES = [{"value": u["value"], "label": u["label"]} for u in BUILTIN_UNIVERSES]
DEFAULT_RANKING_SYSTEMS: list[dict] = []


def _load_universes() -> list[dict]:
    universes = storage.load_json("universes", DEFAULT_UNIVERSES)
    return _dedupe(universes, lambda u: str(u["value"]).strip().lower())


def _load_ranking_systems() -> list[dict]:
    systems = storage.load_json("ranking_systems", DEFAULT_RANKING_SYSTEMS)
    return _dedupe(systems, lambda s: s["id"])


DEFAULT_SETTINGS = {
    "shadowSimId": None,
    "shadowSimIdStatic": None,
}


def _load_settings() -> dict:
    settings = storage.load_json("settings", {})
    return {**DEFAULT_SETTINGS, **settings}


def _save_settings(settings: dict):
    storage.save_json("settings", settings)


# ── Trial counter (selection-bias bookkeeping, atomic read-modify-write) ──────

def _load_trials() -> dict:
    return storage.load_json("trials", {})


def _trials_for(strategy_id: int) -> dict:
    t = _load_trials().get(str(strategy_id)) or {}
    runs = int(t.get("runs", 0))
    extra = int(t.get("extra", 0))
    return {
        "strategyId": strategy_id,
        "runs": runs,
        "extra": extra,
        "total": max(1, runs + extra),
        "total_raw": runs + extra,
        "since": t.get("since"),
    }


def _bump_trials(strategy_id: int, by: int = 1) -> int:
    def _inc(trials: dict) -> dict:
        t = trials.setdefault(str(strategy_id), {"runs": 0, "extra": 0, "since": _utc_now_iso()})
        t["runs"] = int(t.get("runs", 0)) + by
        return trials

    updated = storage.update_json("trials", {}, _inc)
    t = updated[str(strategy_id)]
    return max(1, int(t["runs"]) + int(t.get("extra", 0)))


STRATEGY_CACHE: dict[str, dict] = {}
_SHADOW_TS_CACHE: dict[int, dict] = {}

REBAL_FREQUENCIES = [
    {"value": "Every Day", "label": "Daily"},
    {"value": "Every Week", "label": "Weekly"},
    {"value": "Every 2 Weeks", "label": "Every 2 Weeks"},
    {"value": "Every 4 Weeks", "label": "Every 4 Weeks"},
    {"value": "Every 13 Weeks", "label": "Quarterly"},
    {"value": "Every 26 Weeks", "label": "Semi-Annual"},
    {"value": "Every 52 Weeks", "label": "Annual"},
]

BENCHMARKS = [
    {"value": "SPY", "label": "S&P 500 (SPY)"},
    {"value": "QQQ", "label": "NASDAQ 100 (QQQ)"},
    {"value": "IWM", "label": "Russell 2000 (IWM)"},
    {"value": "DIA", "label": "Dow Jones (DIA)"},
]

# Pre-serialized raw JSON bytes for /api/autocomplete (avoids re-encoding 790 KiB per request)
AUTOCOMPLETE_FILE = Path(__file__).parent / "p123_autocomplete.json"
try:
    _AUTOCOMPLETE_BYTES = AUTOCOMPLETE_FILE.read_bytes()
except Exception:
    _AUTOCOMPLETE_BYTES = b"[]"


# ── API routes ─────────────────────────────────────────────────────────────────

@app.get("/api/config")
def get_config():
    return {
        "universes": _load_universes(),
        "rebalFrequencies": REBAL_FREQUENCIES,
        "benchmarks": BENCHMARKS,
        "allowLiveStrategyEdits": ALLOW_LIVE_STRATEGY_EDITS,
    }


@app.get("/api/quota")
def get_quota():
    return QUOTA_STATE


@app.get("/api/autocomplete")
def get_autocomplete():
    return Response(
        content=_AUTOCOMPLETE_BYTES,
        media_type="application/json",
        headers={"Cache-Control": "public, max-age=86400"},
    )


class SettingsRequest(BaseModel):
    shadowSimId: Optional[int] = None
    shadowSimIdStatic: Optional[int] = None


@app.get("/api/settings")
def get_settings():
    return _load_settings()


@app.put("/api/settings")
def update_settings(req: SettingsRequest):
    for sid in (req.shadowSimId, req.shadowSimIdStatic):
        if sid is not None and sid > 0:
            _validate_shadow_sim(sid)

    def _upd(cur: dict) -> dict:
        cur["shadowSimId"] = req.shadowSimId if (req.shadowSimId or 0) > 0 else None
        cur["shadowSimIdStatic"] = req.shadowSimIdStatic if (req.shadowSimIdStatic or 0) > 0 else None
        return cur

    settings = storage.update_json("settings", dict(DEFAULT_SETTINGS), _upd)
    _SHADOW_TS_CACHE.clear()
    return {**DEFAULT_SETTINGS, **settings}


def _validate_shadow_sim(sim_id: int):
    """A shadow sim must be a plain simulation the account can rerun."""
    try:
        ts_data = p123_get(f"/strategy/{sim_id}/trading-system")
        ts = ts_data.get("tradingSystem", {})
        det = p123_get(f"/strategy/{sim_id}")
        info = det.get("summary", {}).get("generalInfo", {})
    except HTTPException as he:
        raise HTTPException(
            status_code=400,
            detail=f"Shadow sim {sim_id} could not be loaded from Portfolio123: {he.detail}",
        )
    if "assets" in ts:
        raise HTTPException(status_code=400, detail=f"Strategy {sim_id} is a Book — a shadow sim must be a plain Simulation.")
    if info.get("rebalMode") is not None or info.get("nextRebal") is not None:
        raise HTTPException(status_code=400, detail=f"Strategy {sim_id} is a Live Portfolio — a shadow sim must be a Simulation.")
    _SHADOW_TS_CACHE[sim_id] = {
        "sizingMethod": ts.get("rebalance", {}).get("sizingMethod", "DYNAMIC")
    }


class UniverseAddRequest(BaseModel):
    value: str
    label: str


@app.post("/api/universes")
def add_universe(req: UniverseAddRequest):
    def _upd(universes: list[dict]) -> list[dict]:
        for u in universes:
            if u["value"] == req.value:
                u["label"] = req.label
                break
        else:
            universes.append({"value": req.value, "label": req.label})
        return _dedupe(universes, lambda u: str(u["value"]).strip().lower())

    return storage.update_json("universes", DEFAULT_UNIVERSES, _upd)


@app.delete("/api/universes/{value}")
def delete_universe(value: str):
    def _upd(universes: list[dict]) -> list[dict]:
        return [u for u in universes if u["value"] != value]

    return storage.update_json("universes", DEFAULT_UNIVERSES, _upd)


class RankingSystemAddRequest(BaseModel):
    id: int
    name: str


@app.get("/api/ranking-systems")
def list_ranking_systems(q: str = Query(default="")):
    systems = sorted(_load_ranking_systems(), key=lambda x: x["name"])
    if not q:
        return systems
    ql = q.lower()
    return [s for s in systems if ql in s["name"].lower()]


@app.post("/api/ranking-systems")
def add_ranking_system(req: RankingSystemAddRequest):
    def _upd(systems: list[dict]) -> list[dict]:
        for s in systems:
            if s["id"] == req.id:
                s["name"] = req.name
                break
        else:
            systems.append({"id": req.id, "name": req.name})
        return _dedupe(systems, lambda s: s["id"])

    systems = storage.update_json("ranking_systems", DEFAULT_RANKING_SYSTEMS, _upd)
    return sorted(systems, key=lambda x: x["name"])


@app.delete("/api/ranking-systems/{system_id}")
def delete_ranking_system(system_id: int):
    def _upd(systems: list[dict]) -> list[dict]:
        return [s for s in systems if s["id"] != system_id]

    systems = storage.update_json("ranking_systems", DEFAULT_RANKING_SYSTEMS, _upd)
    return sorted(systems, key=lambda x: x["name"])


def _classify_strategy(sid: str, fallback_name: str) -> tuple[dict, bool]:
    """Fetch and cache a strategy's name/type.
    Returns (entry, ok). NEVER caches or persists fallback defaults on transient errors.
    """
    if sid in STRATEGY_CACHE:
        return STRATEGY_CACHE[sid], True
    try:
        det = p123_get(f"/strategy/{sid}", timeout=15)
        ts_data = p123_get(f"/strategy/{sid}/trading-system", timeout=15)
        info = det.get("summary", {}).get("generalInfo", {})
        entry = {
            "name": info.get("name", fallback_name),
            "is_book": "assets" in ts_data.get("tradingSystem", {}),
            "is_live": info.get("rebalMode") is not None or info.get("nextRebal") is not None,
        }
        STRATEGY_CACHE[sid] = entry
        return entry, True
    except Exception as e:
        log.warning("Transient error classifying strategy %s (not persisted): %s", sid, e)
        return {"name": fallback_name, "is_book": False, "is_live": False}, False


@app.get("/api/strategies")
def get_strategies():
    strategies_config = _load_strategies_list()
    results = []
    updates: dict[int, dict] = {}

    for item in strategies_config:
        sid = str(item["id"])
        if "is_book" in item and "is_live" in item and sid not in STRATEGY_CACHE:
            STRATEGY_CACHE[sid] = {
                "name": item.get("name", f"Strategy {sid}"),
                "is_book": item["is_book"],
                "is_live": item["is_live"],
            }
        entry, ok = _classify_strategy(sid, item.get("name", f"Strategy {sid}"))

        # Persist ONLY verified classifications (never overwrite good metadata on transient error).
        if ok and (
            item.get("name") != entry["name"]
            or item.get("is_book") != entry["is_book"]
            or item.get("is_live") != entry["is_live"]
        ):
            updates[int(sid)] = {
                "name": entry["name"],
                "is_book": entry["is_book"],
                "is_live": entry["is_live"],
            }

        if entry["is_book"]:
            label = f"{entry['name']} (Book)"
        elif entry["is_live"]:
            label = f"{entry['name']} (Live Portfolio)"
        else:
            label = f"{entry['name']} (Simulation)"

        results.append({
            "value": int(sid),
            "label": label,
            "isBook": entry["is_book"],
            "isLive": entry["is_live"],
        })

    if updates:
        def _apply_meta(cur: list[dict]) -> list[dict]:
            for it in cur:
                patch_meta = updates.get(int(it["id"]))
                if patch_meta:
                    it.update(patch_meta)
            return _dedupe(cur, lambda s: s["id"])

        storage.update_json("strategies", strategies_config, _apply_meta)

    return results


class StrategyAddRequest(BaseModel):
    id: int


@app.post("/api/strategies")
def add_strategy(req: StrategyAddRequest):
    strategies = _load_strategies_list()
    if any(s["id"] == req.id for s in strategies):
        return get_strategies()

    try:
        det = p123_get(f"/strategy/{req.id}")
        name = det.get("summary", {}).get("generalInfo", {}).get("name", f"Strategy {req.id}")
    except HTTPException:
        raise
    except Exception as e:
        log.warning("Failed to fetch strategy %s: %s", req.id, e)
        raise HTTPException(status_code=400, detail="Failed to fetch strategy from Portfolio123.")

    def _add(cur: list[dict]) -> list[dict]:
        if not any(s["id"] == req.id for s in cur):
            cur.append({"id": req.id, "name": name})
        return _dedupe(cur, lambda s: s["id"])

    storage.update_json("strategies", strategies, _add)
    STRATEGY_CACHE.pop(str(req.id), None)
    return get_strategies()


@app.delete("/api/strategies/{strategy_id}")
def delete_strategy(strategy_id: int):
    def _del(cur: list[dict]) -> list[dict]:
        return [s for s in cur if s["id"] != strategy_id]

    storage.update_json("strategies", [], _del)
    STRATEGY_CACHE.pop(str(strategy_id), None)
    return get_strategies()


class RuleModel(BaseModel):
    formula: str
    disabled: bool = False


def parse_rules(rules: list[Union[RuleModel, str]]) -> list[dict]:
    res = []
    for r in rules:
        if isinstance(r, str):
            if r.strip():
                res.append({"formula": r.strip(), "disabled": False})
        else:
            if r.formula.strip():
                res.append({"formula": r.formula.strip(), "disabled": r.disabled})
    return res


class StrategyUpdateRequest(BaseModel):
    universe: str
    rankingSystem: str
    buyRules: list[Union[RuleModel, str]]
    sellRules: list[Union[RuleModel, str]]
    holdings: int = Field(..., ge=1, le=500)
    rebalFreq: str


@app.post("/api/strategies/{strategy_id}/trading-system")
def update_strategy_trading_system_api(strategy_id: int, req: StrategyUpdateRequest):
    if not ALLOW_LIVE_STRATEGY_EDITS:
        raise HTTPException(
            status_code=403,
            detail="Editing live Portfolio123 strategies is disabled by default (set ALLOW_LIVE_STRATEGY_EDITS=true to opt in).",
        )
    _assert_registered_strategy(strategy_id)
    try:
        ts_data = p123_get(f"/strategy/{strategy_id}/trading-system")
        ts = ts_data.get("tradingSystem", {})

        det_data = p123_get(f"/strategy/{strategy_id}")
        info = det_data.get("summary", {}).get("generalInfo", {})

        is_book = "assets" in ts
        is_live = info.get("rebalMode") is not None or info.get("nextRebal") is not None

        if is_book:
            raise HTTPException(
                status_code=400,
                detail=f"Strategy {strategy_id} is a Book strategy, which cannot be modified.",
            )

        if not is_live:
            raise HTTPException(
                status_code=400,
                detail=f"Strategy {strategy_id} is a Simulated strategy (SIM). Use /commit to update simulated strategies.",
            )

        rebal = ts.get("rebalance", {})
        sizing_method = rebal.get("sizingMethod", "DYNAMIC")
        rebal_params = _build_rebal_params(sizing_method, req.holdings, req.rebalFreq, rebal)

        payload = {
            "universe": _universe_param(req.universe),
            "rankingSystem": req.rankingSystem,
            "rankingMethod": ts.get("rankingMethod", 0),
            "buyRules": parse_rules(req.buyRules),
            "sellRules": parse_rules(req.sellRules),
            "rebalance": rebal_params,
        }

        p123_post(f"/strategy/{strategy_id}/trading-system", payload)

        sid_str = str(strategy_id)
        if sid_str in STRATEGY_CACHE:
            STRATEGY_CACHE[sid_str]["name"] = info.get("name", STRATEGY_CACHE[sid_str]["name"])

        return {
            "status": "success",
            "message": f"Strategy {strategy_id} successfully updated on Portfolio123.",
            "quota": QUOTA_STATE,
        }

    except HTTPException:
        raise
    except Exception as e:
        log.error("update_strategy_trading_system error: %s", e, exc_info=True)
        raise HTTPException(status_code=400, detail="Failed to update strategy trading system.")


class BacktestRequest(BaseModel):
    strategyId: int
    startDate: str
    endDate: str
    universe: Optional[str] = None
    rankingSystem: Optional[str] = None
    buyRules: Optional[list[Union[RuleModel, str]]] = None
    sellRules: Optional[list[Union[RuleModel, str]]] = None
    holdings: Optional[int] = Field(default=None, ge=1, le=500)
    rebalFreq: Optional[str] = None


def _universe_param(universe: str) -> Union[str, int]:
    universe = universe.strip()
    if universe.isdigit():
        return -int(universe)
    return universe


def _build_rebal_params(
    sizing_method: str,
    holdings: Optional[int],
    rebal_freq: Optional[str],
    fallback_rebal: dict,
) -> dict:
    if holdings is not None and holdings < 1:
        raise HTTPException(status_code=422, detail="holdings must be at least 1.")
    freq = rebal_freq if rebal_freq else fallback_rebal.get("rebalFreq", "Every Week")
    extra: dict[str, Any] = {}
    if "useMargin" in fallback_rebal:
        extra["useMargin"] = fallback_rebal["useMargin"]

    if sizing_method in ("STATIC", "STATIC_OLD"):
        if holdings is not None:
            pos_weight = round(100.0 / holdings, 2)
        else:
            pos_weight = fallback_rebal.get("posWeight", 6.67)
        return {"sizingMethod": sizing_method, "rebalFreq": freq, "posWeight": pos_weight, **extra}
    return {
        "sizingMethod": "DYNAMIC",
        "numPos": holdings if holdings is not None else fallback_rebal.get("numPos", 15),
        "rebalFreq": freq,
        "reconFreq": freq,
        **extra,
    }


def _map_universe_uid_to_code(universe_uid: int, universe_name: str) -> str:
    if universe_uid < 0:
        return str(abs(universe_uid))
    if universe_uid in BUILTIN_UNIVERSE_UIDS:
        return BUILTIN_UNIVERSE_UIDS[universe_uid]

    name = universe_name.strip().lower()
    if not name:
        return universe_name
    for u in BUILTIN_UNIVERSES:
        if name == u["value"].lower() or name == u["label"].lower() or name in u["aliases"]:
            return u["value"]
    for u in BUILTIN_UNIVERSES:
        if any(len(a) > 4 and a in name for a in u["aliases"]):
            return u["value"]
    return universe_name


@app.get("/api/strategies/{strategy_id}/trading-system")
def get_strategy_trading_system(strategy_id: int):
    _assert_registered_strategy(strategy_id)
    try:
        ts_data = p123_get(f"/strategy/{strategy_id}/trading-system")
        ts = ts_data.get("tradingSystem", {})

        det_data = p123_get(f"/strategy/{strategy_id}")
        info = det_data.get("summary", {}).get("generalInfo", {})

        sid_str = str(strategy_id)
        is_book = "assets" in ts
        is_live = info.get("rebalMode") is not None or info.get("nextRebal") is not None

        if sid_str not in STRATEGY_CACHE:
            STRATEGY_CACHE[sid_str] = {
                "name": info.get("name", f"Strategy {strategy_id}"),
                "is_book": is_book,
                "is_live": is_live,
            }

        if is_book:
            raise HTTPException(
                status_code=400,
                detail=f"Strategy {strategy_id} is a Book strategy and does not support individual rules-based backtests.",
            )

        buy_rules = [{"formula": r.get("formula", ""), "disabled": r.get("disabled", False)} for r in ts.get("buyRules", [])]
        sell_rules = [{"formula": r.get("formula", ""), "disabled": r.get("disabled", False)} for r in ts.get("sellRules", [])]

        rebal = ts.get("rebalance", {})
        holdings = rebal.get("numPos", 15)
        if rebal.get("sizingMethod") in ("STATIC", "STATIC_OLD"):
            pos_weight = rebal.get("posWeight", 6.67)
            if pos_weight > 0:
                holdings = max(1, int(round(100.0 / pos_weight)))

        ranking_sys = ts.get("rankingSystem", "")
        ranking_sys_uid = ts.get("rankingSystemUid")
        if ranking_sys_uid:
            try:
                def _auto_reg_rs(cur: list[dict]) -> list[dict]:
                    if not any(rs["id"] == ranking_sys_uid for rs in cur):
                        cur.append({"id": ranking_sys_uid, "name": ranking_sys})
                    return _dedupe(cur, lambda s: s["id"])

                systems = storage.update_json("ranking_systems", DEFAULT_RANKING_SYSTEMS, _auto_reg_rs)
                for rs in systems:
                    if rs["id"] == ranking_sys_uid:
                        ranking_sys = rs["name"]
                        break
            except Exception as e:
                log.warning("Failed to auto-register ranking system: %s", e)

        universe_uid = ts.get("universeUid", 0)
        universe_name = ts.get("universe", "SP500")
        universe_code = _map_universe_uid_to_code(universe_uid, universe_name)

        try:
            norm = universe_code.strip().lower()
            def _auto_reg_u(cur: list[dict]) -> list[dict]:
                if not any(str(u["value"]).strip().lower() == norm for u in cur):
                    cur.append({"value": universe_code, "label": universe_name})
                return _dedupe(cur, lambda u: str(u["value"]).strip().lower())

            storage.update_json("universes", DEFAULT_UNIVERSES, _auto_reg_u)
        except Exception as e:
            log.warning("Failed to auto-register universe: %s", e)

        return {
            "universe": universe_code,
            "rankingSystem": ranking_sys,
            "buyRules": buy_rules if buy_rules else [{"formula": "", "disabled": False}],
            "sellRules": sell_rules if sell_rules else [{"formula": "", "disabled": False}],
            "holdings": holdings,
            "rebalFreq": rebal.get("rebalFreq", "Every Week"),
            "benchmark": info.get("benchmark", "SPY"),
            "sizingMethod": rebal.get("sizingMethod", "DYNAMIC"),
        }
    except HTTPException:
        raise
    except Exception as e:
        log.error("get_strategy_trading_system error: %s", e, exc_info=True)
        raise HTTPException(status_code=400, detail="Failed to load strategy trading system.")


def _shadow_sizing_method(shadow_id: int) -> str:
    if shadow_id not in _SHADOW_TS_CACHE:
        ts_data = p123_get(f"/strategy/{shadow_id}/trading-system")
        _SHADOW_TS_CACHE[shadow_id] = {
            "sizingMethod": ts_data.get("tradingSystem", {}).get("rebalance", {}).get("sizingMethod", "DYNAMIC")
        }
    return _SHADOW_TS_CACHE[shadow_id]["sizingMethod"]


def _pick_shadow_sim(target_sizing: str) -> Optional[int]:
    settings = _load_settings()
    dyn = settings.get("shadowSimId")
    static = settings.get("shadowSimIdStatic")
    if target_sizing in ("STATIC", "STATIC_OLD") and static:
        return static
    return dyn or static


def _run_rerun(
    run_id: int,
    target_ts: dict,
    req: BacktestRequest,
    sizing_method: str,
    trials: int = 1,
    *,
    lightweight: bool = False,
) -> dict:
    """Rerun `run_id` with requested config, invalidating cached transactions for `run_id`."""
    rebal = target_ts.get("rebalance", {})
    rebal_params = _build_rebal_params(sizing_method, req.holdings, req.rebalFreq, rebal)

    buy_rules = parse_rules(req.buyRules) if req.buyRules is not None else target_ts.get("buyRules", [])
    sell_rules = parse_rules(req.sellRules) if req.sellRules is not None else target_ts.get("sellRules", [])

    universe = _universe_param(req.universe) if req.universe is not None else target_ts.get("universe", "SP500")
    ranking_system = req.rankingSystem if req.rankingSystem is not None else target_ts.get("rankingSystem", "")

    rerun_payload = {
        "startDt": req.startDate,
        "endDt": req.endDate,
        "saveTrans": True,
        "universe": universe,
        "rankingSystem": ranking_system,
        "rankingMethod": target_ts.get("rankingMethod", 0),
        "buyRules": buy_rules,
        "sellRules": sell_rules,
        "rebalance": rebal_params,
    }

    try:
        p123_post(
            f"/strategy/{run_id}/rerun",
            rerun_payload,
            timeout=(P123_CONNECT_TIMEOUT, P123_RERUN_TIMEOUT),
        )
    except HTTPException as he:
        if "Only StrategySim supported" in str(he.detail):
            raise HTTPException(
                status_code=400,
                detail=f"Strategy {run_id} is a Live Portfolio or Designer Model, not a Simulation (SIM).",
            )
        raise

    # Invalidate cached transactions for this sim_id so Monte Carlo / Trades tab never read stale trades!
    _invalidate_trans_cache(run_id)

    raw_results = p123_get(f"/strategy/{run_id}", timeout=(P123_CONNECT_TIMEOUT, 180))
    return build_response(raw_results, trials=trials, lightweight=lightweight)


def _execute_shadow_backtest(
    req: BacktestRequest,
    *,
    target_ts: Optional[dict] = None,
    lightweight: bool = False,
) -> dict:
    """Shared backtest execution helper (fail-closed if no shadow sim is configured)."""
    _assert_registered_strategy(req.strategyId)

    if target_ts is None:
        try:
            ts_data = p123_get(f"/strategy/{req.strategyId}/trading-system")
            target_ts = ts_data.get("tradingSystem", {})
        except HTTPException:
            raise
        except Exception as e:
            log.error("Failed to fetch baseline trading system for %s: %s", req.strategyId, e)
            raise HTTPException(
                status_code=400,
                detail=f"Failed to fetch baseline trading system details for strategy {req.strategyId}.",
            )

    target_sizing = target_ts.get("rebalance", {}).get("sizingMethod", "DYNAMIC")
    shadow_id = _pick_shadow_sim(target_sizing)
    if not shadow_id:
        # Fail closed: never silently overwrite a real strategy when shadowSimId is unset.
        raise HTTPException(
            status_code=400,
            detail=(
                "No shadow sim configured in Settings. Create a scratch Simulation (SIM) on "
                "Portfolio123 and set its ID in Settings so backtests never overwrite real strategies."
            ),
        )

    sizing_method = _shadow_sizing_method(shadow_id)
    warning = None
    if sizing_method != target_sizing and target_sizing in ("STATIC", "STATIC_OLD"):
        warning = (
            "Target uses STATIC position sizing but the shadow sim is DYNAMIC — "
            "test results use dynamic sizing (equal position count). Add a STATIC "
            "shadow sim in Settings for an exact match."
        )

    trials = _trials_for(req.strategyId)["total_raw"] + 1
    result = _run_rerun(shadow_id, target_ts, req, sizing_method, trials=trials, lightweight=lightweight)
    _bump_trials(req.strategyId)
    result["runSimId"] = shadow_id
    result["shadowUsed"] = True
    result["warning"] = warning
    result["quota"] = QUOTA_STATE
    return result


@app.post("/api/backtest")
def run_backtest(req: BacktestRequest):
    return _execute_shadow_backtest(req, target_ts=None, lightweight=False)


# ── Async backtest jobs (avoids browser / NAT idle timeouts on long runs) ────
_BACKTEST_LOCK = threading.Lock()
_BACKTEST_JOBS: dict[str, dict[str, Any]] = {}
_BACKTEST_ACTIVE_ID: Optional[str] = None
_BACKTEST_JOB_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_BACKTEST_JOBS_MAX = 8
_BACKTEST_RESULTS_KEEP = 2


def _backtest_job_view(job: dict[str, Any]) -> dict[str, Any]:
    elapsed = (
        round(time.monotonic() - job["startedMono"], 1)
        if job["state"] == "running"
        else job["elapsedSec"]
    )
    return {
        "jobId": job["jobId"],
        "state": job["state"],
        "strategyId": job["strategyId"],
        "startDate": job["startDate"],
        "endDate": job["endDate"],
        "startedAt": job["startedAt"],
        "finishedAt": job["finishedAt"],
        "elapsedSec": elapsed,
        "result": job["result"],
        "error": job["error"],
        "statusCode": job["statusCode"],
        "quota": QUOTA_STATE,
    }


def _prune_backtest_jobs_locked() -> None:
    # Keep at most _BACKTEST_JOBS_MAX entries and trim heavy result payloads on older jobs.
    while len(_BACKTEST_JOBS) > _BACKTEST_JOBS_MAX:
        oldest_key = next(iter(_BACKTEST_JOBS))
        if oldest_key == _BACKTEST_ACTIVE_ID:
            break
        _BACKTEST_JOBS.pop(oldest_key, None)
    done_with_results = [
        jid for jid, j in _BACKTEST_JOBS.items()
        if j["state"] == "done" and j["result"] is not None
    ]
    for jid in done_with_results[:-_BACKTEST_RESULTS_KEEP]:
        _BACKTEST_JOBS[jid]["result"] = None


def _backtest_worker(job_id: str, req: BacktestRequest) -> None:
    global _BACKTEST_ACTIVE_ID
    try:
        res = _execute_shadow_backtest(req, target_ts=None, lightweight=False)
        with _BACKTEST_LOCK:
            job = _BACKTEST_JOBS.get(job_id)
            if job is not None:
                job["state"] = "done"
                job["result"] = res
                job["finishedAt"] = _utc_now_iso()
                job["elapsedSec"] = round(time.monotonic() - job["startedMono"], 1)
            if _BACKTEST_ACTIVE_ID == job_id:
                _BACKTEST_ACTIVE_ID = None
            _prune_backtest_jobs_locked()
    except HTTPException as he:
        with _BACKTEST_LOCK:
            job = _BACKTEST_JOBS.get(job_id)
            if job is not None:
                job["state"] = "error"
                job["error"] = str(he.detail)
                job["statusCode"] = he.status_code
                job["finishedAt"] = _utc_now_iso()
                job["elapsedSec"] = round(time.monotonic() - job["startedMono"], 1)
            if _BACKTEST_ACTIVE_ID == job_id:
                _BACKTEST_ACTIVE_ID = None
    except Exception as e:
        log.error("Async backtest job %s failed: %s", job_id, e, exc_info=True)
        with _BACKTEST_LOCK:
            job = _BACKTEST_JOBS.get(job_id)
            if job is not None:
                job["state"] = "error"
                job["error"] = "Backtest failed — see server logs."
                job["statusCode"] = 500
                job["finishedAt"] = _utc_now_iso()
                job["elapsedSec"] = round(time.monotonic() - job["startedMono"], 1)
            if _BACKTEST_ACTIVE_ID == job_id:
                _BACKTEST_ACTIVE_ID = None


@app.post("/api/backtest/start", status_code=202)
def start_backtest(req: BacktestRequest):
    global _BACKTEST_ACTIVE_ID
    _assert_registered_strategy(req.strategyId)
    settings = _load_settings()
    if not (settings.get("shadowSimId") or settings.get("shadowSimIdStatic")):
        raise HTTPException(
            status_code=400,
            detail=(
                "No shadow sim configured in Settings. Create a scratch Simulation (SIM) on "
                "Portfolio123 and set its ID in Settings so backtests never overwrite real strategies."
            ),
        )

    with _PERTURB_LOCK:
        if _PERTURB_STATE.get("state") == "running":
            raise HTTPException(
                status_code=409,
                detail="A perturbation job is currently running on the shadow sim — wait for it to finish or cancel it first.",
            )
    with _BACKTEST_LOCK:
        if _BACKTEST_ACTIVE_ID and _BACKTEST_JOBS.get(_BACKTEST_ACTIVE_ID, {}).get("state") == "running":
            raise HTTPException(
                status_code=409,
                detail="A backtest is already running on the shadow sim — wait for it to finish.",
            )
        job_id = secrets.token_hex(8)
        started_at = _utc_now_iso()
        _BACKTEST_JOBS[job_id] = {
            "jobId": job_id,
            "state": "running",
            "strategyId": req.strategyId,
            "startDate": req.startDate,
            "endDate": req.endDate,
            "startedAt": started_at,
            "startedMono": time.monotonic(),
            "finishedAt": None,
            "elapsedSec": 0.0,
            "result": None,
            "error": None,
            "statusCode": None,
        }
        _BACKTEST_ACTIVE_ID = job_id
        _prune_backtest_jobs_locked()

    threading.Thread(target=_backtest_worker, args=(job_id, req), daemon=True).start()
    return {"jobId": job_id, "state": "running", "startedAt": started_at}


@app.get("/api/backtest/status")
def latest_backtest_status():
    with _BACKTEST_LOCK:
        if _BACKTEST_ACTIVE_ID and _BACKTEST_ACTIVE_ID in _BACKTEST_JOBS:
            return _backtest_job_view(_BACKTEST_JOBS[_BACKTEST_ACTIVE_ID])
        if _BACKTEST_JOBS:
            latest = list(_BACKTEST_JOBS.values())[-1]
            return _backtest_job_view(latest)
    return {"state": "idle", "quota": QUOTA_STATE}


@app.get("/api/backtest/status/{job_id}")
def backtest_status(job_id: str):
    if not _BACKTEST_JOB_ID_RE.match(job_id):
        raise HTTPException(status_code=400, detail="Invalid backtest job id.")
    with _BACKTEST_LOCK:
        job = _BACKTEST_JOBS.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Backtest job not found (the server may have restarted).")
        return _backtest_job_view(job)


@app.post("/api/strategies/{strategy_id}/commit")
def commit_strategy(strategy_id: int, req: BacktestRequest):
    """Persist tested config to the REAL simulation by rerunning it once."""
    _assert_registered_strategy(strategy_id)
    try:
        ts_data = p123_get(f"/strategy/{strategy_id}/trading-system")
        ts = ts_data.get("tradingSystem", {})
    except HTTPException:
        raise
    except Exception as e:
        log.error("Failed to fetch strategy %s for commit: %s", strategy_id, e)
        raise HTTPException(status_code=400, detail=f"Failed to fetch strategy {strategy_id}.")

    sizing_method = ts.get("rebalance", {}).get("sizingMethod", "DYNAMIC")
    result = _run_rerun(strategy_id, ts, req, sizing_method, trials=_trials_for(strategy_id)["total"])
    result["runSimId"] = strategy_id
    result["shadowUsed"] = False
    result["warning"] = None
    result["quota"] = QUOTA_STATE
    result["message"] = f"Configuration committed to simulation {strategy_id} on Portfolio123."
    return result


@app.get("/api/strategies/{strategy_id}/transactions")
def get_strategy_transactions(strategy_id: int, start: str, end: str):
    _assert_registered_strategy(strategy_id)
    # Routed through _fetch_transactions_cached so tab switches do not re-burn P123 credits.
    trans = _fetch_transactions_cached(strategy_id, start, end)
    return {"trans": trans, "quota": QUOTA_STATE}


# ── Trials & statistical survival ────────────────────────────────────────────

class TrialsUpdateRequest(BaseModel):
    extra: Optional[int] = Field(default=None, ge=0, le=survival.MAX_TRIALS)
    reset: bool = False


@app.get("/api/strategies/{strategy_id}/trials")
def get_trials(strategy_id: int):
    _assert_registered_strategy(strategy_id)
    return _trials_for(strategy_id)


@app.put("/api/strategies/{strategy_id}/trials")
def update_trials(strategy_id: int, req: TrialsUpdateRequest):
    _assert_registered_strategy(strategy_id)

    def _upd(trials: dict) -> dict:
        t = trials.setdefault(str(strategy_id), {"runs": 0, "extra": 0, "since": _utc_now_iso()})
        if req.reset:
            t["runs"] = 0
            t["since"] = _utc_now_iso()
        if req.extra is not None:
            t["extra"] = min(max(0, int(req.extra)), survival.MAX_TRIALS)
        return trials

    storage.update_json("trials", {}, _upd)
    return _trials_for(strategy_id)


class SurvivalRecomputeRequest(BaseModel):
    srDaily: float
    n: int = Field(..., ge=3)
    skew: float = 0.0
    kurt: float = 3.0
    trials: int = Field(default=1, ge=1, le=survival.MAX_TRIALS)


@app.post("/api/survival/dsr")
def recompute_dsr(req: SurvivalRecomputeRequest):
    return survival.dsr_block(req.srDaily, req.n, req.skew, req.kurt, req.trials)


# ── Factor attribution ───────────────────────────────────────────────────────

class AttributionRequest(BaseModel):
    equityCurve: list[dict]
    refresh: bool = False


@app.post("/api/attribution")
def run_attribution(req: AttributionRequest):
    data, meta = factors.load_factors(force_refresh=req.refresh)
    if not data:
        raise HTTPException(
            status_code=502,
            detail="Could not load Fama-French factor data and no cached copy exists.",
        )
    with _COMPUTE_SEM:
        try:
            res = factors.attribute(req.equityCurve, data)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    res["factorData"] = meta
    return res


# ── Perturbation testing ──────────────────────────────────────────────────────

_PERTURB_LOCK = threading.Lock()
_PERTURB_CANCEL = threading.Event()
_PERTURB_STATE: dict[str, Any] = {"state": "idle", "runs": []}
_PERTURB_RETURNS: dict[str, Any] = {"dates": None, "returns": {}}

_PBO_CACHE_LOCK = threading.Lock()
_PBO_CACHE: dict[tuple[str, int], dict] = {}
_PBO_CACHE_MAX = 16


def _curve_returns(curve: list[dict]) -> tuple[list[str], list[float]]:
    pts = [
        p for p in curve
        if p.get("portfolio") is not None and math.isfinite(float(p["portfolio"])) and float(p["portfolio"]) > 0
    ]
    dates, rets = [], []
    for a, b in zip(pts[:-1], pts[1:]):
        pa, pb = float(a["portfolio"]), float(b["portfolio"])
        if pa > 0 and pb > 0:
            dates.append(str(b["date"])[:10])
            rets.append(round(pb / pa - 1.0, 7))
    return dates, rets


class PerturbRun(BaseModel):
    id: str
    label: str
    group: str
    param: Optional[str] = None
    value: Optional[Union[float, str]] = None
    base: Optional[Union[float, str]] = None
    config: BacktestRequest


class PerturbStartRequest(BaseModel):
    runs: list[PerturbRun]
    quotaFloor: int = Field(default=500, ge=100)


def _perturb_snapshot() -> dict:
    with _PERTURB_LOCK:
        return json.loads(json.dumps(_PERTURB_STATE))


def _config_key(cfg: Optional[dict]) -> str:
    return json.dumps(cfg or {}, sort_keys=True)


_PERTURB_INDEX_MAX = 20
_JOB_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}$")


def _perturb_job_summary(snap: dict, strategies: Optional[list[dict]] = None) -> dict:
    runs = snap.get("runs", [])
    params = sorted({r.get("param") for r in runs if r.get("param")})
    base = next((r for r in runs if r.get("group") == "baseline" and r.get("metrics")), None)
    cfg = (base or (runs[0] if runs else {})).get("config") or {}
    sid = cfg.get("strategyId")
    if strategies is None:
        strategies = _load_strategies_list()
    strategy = next(
        (s["name"] for s in strategies if s["id"] == sid),
        f"Strategy {sid}" if sid else "?",
    )
    return {
        "jobId": snap.get("jobId"),
        "startedAt": snap.get("startedAt"),
        "finishedAt": snap.get("finishedAt"),
        "state": snap.get("state"),
        "total": snap.get("total"),
        "completed": snap.get("completed"),
        "params": params,
        "baselineCagr": (base or {}).get("metrics", {}).get("cagr"),
        "window": f"{cfg.get('startDate', '?')} → {cfg.get('endDate', '?')}",
        "strategyId": sid,
        "strategy": strategy,
    }


def _update_perturb_index(snap: dict):
    entry = _perturb_job_summary(snap)

    def _upd(index: list[dict]) -> list[dict]:
        filtered = [e for e in index if e.get("jobId") != entry["jobId"]]
        filtered.insert(0, entry)
        return filtered[:_PERTURB_INDEX_MAX]

    storage.update_json("perturb_jobs", [], _upd)


def _persist_perturb(final: bool = False):
    snap = _perturb_snapshot()
    storage.save_json("perturb_last", snap, compact=True)
    if final and snap.get("jobId"):
        job_id = snap["jobId"]
        storage.save_json(f"perturb_job_{job_id}", snap, compact=True)
        _update_perturb_index(snap)
        with _PERTURB_LOCK:
            rets = dict(_PERTURB_RETURNS["returns"])
            dates = _PERTURB_RETURNS["dates"]
        if len(rets) >= 2:
            storage.save_json(
                f"perturb_returns_{job_id}",
                {"dates": dates, "returns": rets},
                compact=True,
            )
        # Release per-variant return arrays from RAM once persisted to storage
        with _PERTURB_LOCK:
            _PERTURB_RETURNS["dates"] = None
            _PERTURB_RETURNS["returns"] = {}


def _perturb_worker(runs: list[PerturbRun], quota_floor: int):
    consecutive_errors = 0
    final_state = "done"
    # Hoist target strategy trading-system fetch ONCE per unique strategyId instead of 200×!
    baseline_ts_cache: dict[int, dict] = {}

    for i, run in enumerate(runs):
        if _PERTURB_CANCEL.is_set():
            final_state = "cancelled"
            break
        with _PERTURB_LOCK:
            prefilled = bool(_PERTURB_STATE["runs"][i].get("metrics"))
        if prefilled:
            with _PERTURB_LOCK:
                _PERTURB_STATE["completed"] = i + 1
            continue
        qr = QUOTA_STATE.get("quotaRemaining")
        if qr is not None and qr < quota_floor:
            final_state = "halted_quota"
            break

        quota_before = QUOTA_STATE.get("quotaRemaining")
        started = time.time()
        try:
            sid = run.config.strategyId
            if sid not in baseline_ts_cache:
                ts_data = p123_get(f"/strategy/{sid}/trading-system")
                baseline_ts_cache[sid] = ts_data.get("tradingSystem", {})
            # lightweight=True skips unused rolling/drawdown/annual/survival curves on sweep variants
            result = _execute_shadow_backtest(
                run.config,
                target_ts=baseline_ts_cache[sid],
                lightweight=True,
            )
            entry: dict[str, Any] = {
                "metrics": result.get("metrics"),
                "warning": result.get("warning"),
                "elapsedSec": round(time.time() - started, 1),
            }
            dts, rets = _curve_returns(result.get("equityCurve") or [])
            with _PERTURB_LOCK:
                if _PERTURB_RETURNS["dates"] is None:
                    _PERTURB_RETURNS["dates"] = dts
                if dts == _PERTURB_RETURNS["dates"]:
                    _PERTURB_RETURNS["returns"][run.id] = rets
            consecutive_errors = 0
        except HTTPException as he:
            entry = {"error": str(he.detail), "elapsedSec": round(time.time() - started, 1)}
            consecutive_errors += 1
        except Exception as e:
            log.error("Perturbation run %s failed: %s", run.id, e, exc_info=True)
            entry = {"error": "Perturbation run failed — see server logs.", "elapsedSec": round(time.time() - started, 1)}
            consecutive_errors += 1

        quota_after = QUOTA_STATE.get("quotaRemaining")
        if quota_before is not None and quota_after is not None:
            entry["costCredits"] = max(0, quota_before - quota_after)

        with _PERTURB_LOCK:
            _PERTURB_STATE["runs"][i].update(entry)
            _PERTURB_STATE["completed"] = i + 1
            _PERTURB_STATE["quotaRemaining"] = quota_after
        _persist_perturb()

        if consecutive_errors and (run.group == "baseline" or consecutive_errors >= 2):
            final_state = "error"
            break

    with _PERTURB_LOCK:
        _PERTURB_STATE["state"] = final_state
        _PERTURB_STATE["finishedAt"] = _utc_now_iso()
    _persist_perturb(final=True)


@app.post("/api/perturb/start")
def perturb_start(req: PerturbStartRequest):
    if not req.runs:
        raise HTTPException(status_code=400, detail="No perturbation runs supplied.")
    if len(req.runs) > 200:
        raise HTTPException(status_code=400, detail="Perturbation jobs are capped at 200 runs.")
    for r in req.runs:
        _assert_registered_strategy(r.config.strategyId)

    settings = _load_settings()
    if not (settings.get("shadowSimId") or settings.get("shadowSimIdStatic")):
        raise HTTPException(
            status_code=400,
            detail="Perturbation testing requires a shadow sim in Settings.",
        )

    with _BACKTEST_LOCK:
        if _BACKTEST_ACTIVE_ID and _BACKTEST_JOBS.get(_BACKTEST_ACTIVE_ID, {}).get("state") == "running":
            raise HTTPException(
                status_code=409,
                detail="A backtest is currently running on the shadow sim — wait for it to finish first.",
            )
    with _PERTURB_LOCK:
        if _PERTURB_STATE.get("state") == "running":
            raise HTTPException(status_code=409, detail="A perturbation job is already running.")
        _PERTURB_CANCEL.clear()
        _PERTURB_STATE.clear()
        _PERTURB_RETURNS["dates"] = None
        _PERTURB_RETURNS["returns"] = {}
        _PERTURB_STATE.update({
            "jobId": datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"),
            "state": "running",
            "startedAt": _utc_now_iso(),
            "finishedAt": None,
            "total": len(req.runs),
            "completed": 0,
            "quotaFloor": req.quotaFloor,
            "quotaRemaining": QUOTA_STATE.get("quotaRemaining"),
            "runs": [
                {
                    "id": r.id,
                    "label": r.label,
                    "group": r.group,
                    "param": r.param,
                    "value": r.value,
                    "base": r.base,
                    "config": r.config.model_dump(),
                }
                for r in req.runs
            ],
        })

    last = storage.load_json("perturb_last", None)
    if last:
        prev_base = next((r for r in last.get("runs", []) if r.get("group") == "baseline" and r.get("metrics")), None)
        with _PERTURB_LOCK:
            new_base = next((r for r in _PERTURB_STATE["runs"] if r["group"] == "baseline"), None)
            if prev_base and new_base and _config_key(prev_base.get("config")) == _config_key(new_base.get("config")):
                new_base.update({
                    "metrics": prev_base["metrics"],
                    "warning": prev_base.get("warning"),
                    "costCredits": 0,
                    "reused": True,
                })
                prev_rets = (
                    storage.load_json(f"perturb_returns_{last.get('jobId')}", None)
                    if last.get("jobId") and _JOB_ID_RE.match(str(last.get("jobId")))
                    else None
                )
                if prev_rets and prev_base.get("id") in prev_rets.get("returns", {}):
                    _PERTURB_RETURNS["dates"] = prev_rets["dates"]
                    _PERTURB_RETURNS["returns"][new_base["id"]] = prev_rets["returns"][prev_base["id"]]

    threading.Thread(target=_perturb_worker, args=(req.runs, req.quotaFloor), daemon=True).start()
    return {"jobId": _PERTURB_STATE["jobId"], "total": len(req.runs)}


@app.get("/api/perturb/status")
def perturb_status():
    snap = _perturb_snapshot()
    if snap.get("state") == "idle":
        last = storage.load_json("perturb_last", None)
        if last:
            if last.get("state") == "running":
                last["state"] = "error"
                last["interrupted"] = True
                storage.save_json("perturb_last", last, compact=True)
                if last.get("jobId") and _JOB_ID_RE.match(str(last["jobId"])):
                    storage.save_json(f"perturb_job_{last['jobId']}", last, compact=True)
                    _update_perturb_index(last)
            return {**last, "quota": QUOTA_STATE}
    return {**snap, "quota": QUOTA_STATE}


@app.get("/api/perturb/jobs")
def perturb_jobs():
    index = storage.load_json("perturb_jobs", [])
    if not index:
        last = storage.load_json("perturb_last", None)
        if last and last.get("jobId") and _JOB_ID_RE.match(str(last["jobId"])):
            storage.save_json(f"perturb_job_{last['jobId']}", last, compact=True)
            _update_perturb_index(last)
            index = storage.load_json("perturb_jobs", [])
    changed = False
    strategies = None
    for i, entry in enumerate(index):
        if "strategy" not in entry and entry.get("jobId") and _JOB_ID_RE.match(str(entry["jobId"])):
            job = storage.load_json(f"perturb_job_{entry['jobId']}", None)
            if job:
                if strategies is None:
                    strategies = _load_strategies_list()
                index[i] = _perturb_job_summary(job, strategies)
                changed = True
    if changed:
        storage.save_json("perturb_jobs", index)
    return index


@app.get("/api/perturb/jobs/{job_id}")
def perturb_job(job_id: str):
    if not _JOB_ID_RE.match(job_id):
        raise HTTPException(status_code=400, detail="Invalid job id.")
    job = storage.load_json(f"perturb_job_{job_id}", None)
    if not job:
        raise HTTPException(status_code=404, detail=f"Perturbation job {job_id} not found.")
    return job


@app.get("/api/perturb/jobs/{job_id}/pbo")
def perturb_pbo(job_id: str, splits: int = Query(default=16, ge=4, le=20)):
    if not _JOB_ID_RE.match(job_id):
        raise HTTPException(status_code=400, detail="Invalid job id.")
    if splits % 2:
        splits += 1

    cache_key = (job_id, splits)
    with _PBO_CACHE_LOCK:
        hit = _PBO_CACHE.get(cache_key)
        if hit is not None:
            return hit

    data = storage.load_json(f"perturb_returns_{job_id}", None)
    if not data:
        with _PERTURB_LOCK:
            if _PERTURB_STATE.get("jobId") == job_id and len(_PERTURB_RETURNS["returns"]) >= 2:
                data = {"dates": _PERTURB_RETURNS["dates"], "returns": dict(_PERTURB_RETURNS["returns"])}
    if not data or len(data.get("returns", {})) < 2:
        raise HTTPException(
            status_code=404,
            detail="No per-variant return series stored for this job (fewer than two successful variants).",
        )
    ids = list(data["returns"].keys())
    matrix = np.column_stack([data["returns"][i] for i in ids])
    with _COMPUTE_SEM:
        try:
            res = pbo.cscv(matrix, splits=splits)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    res["jobId"] = job_id
    res["configIds"] = ids

    # Cache immutable completed-job PBO results
    with _PBO_CACHE_LOCK:
        if len(_PBO_CACHE) >= _PBO_CACHE_MAX:
            _PBO_CACHE.pop(next(iter(_PBO_CACHE)))
        _PBO_CACHE[cache_key] = res
    return res


@app.post("/api/perturb/cancel")
def perturb_cancel():
    with _PERTURB_LOCK:
        if _PERTURB_STATE.get("state") != "running":
            raise HTTPException(status_code=400, detail="No perturbation job is running.")
    _PERTURB_CANCEL.set()
    return {"status": "cancelling"}


# ── Monte Carlo & robustness analytics ────────────────────────────────────────

_TRANS_CACHE_LOCK = threading.Lock()
_TRANS_CACHE: dict[tuple[int, str, str], list[dict]] = {}
_TRANS_CACHE_MAX = 6


def _invalidate_trans_cache(sim_id: int) -> None:
    with _TRANS_CACHE_LOCK:
        for k in [key for key in _TRANS_CACHE if key[0] == sim_id]:
            _TRANS_CACHE.pop(k, None)


def _fetch_transactions_cached(sim_id: int, start: str, end: str) -> list[dict]:
    key = (sim_id, start, end)
    with _TRANS_CACHE_LOCK:
        cached = _TRANS_CACHE.get(key)
        if cached is not None:
            return cached

    data = p123_get(
        f"/strategy/{sim_id}/transactions",
        params={"start": start, "end": end},
        timeout=(P123_CONNECT_TIMEOUT, 180),
    )
    trans = data.get("trans", []) if isinstance(data, dict) else (data or [])

    with _TRANS_CACHE_LOCK:
        if len(_TRANS_CACHE) >= _TRANS_CACHE_MAX:
            _TRANS_CACHE.pop(next(iter(_TRANS_CACHE)))
        _TRANS_CACHE[key] = trans
    return trans


def _tget(t: dict, *keys, default=None):
    for k in keys:
        if k in t and t[k] is not None:
            return t[k]
    return default


_SPLIT_RATIO_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[:x/]\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_TXN_ACTION_PRIORITY = {"SPLIT": 0, "BUY": 1, "SHORT": 1, "SELL": 2, "COVER": 2}


def _round_trip_pnl(trans: list[dict]) -> list[float]:
    """Pair BUY/SELL (and SHORT/COVER) into FIFO round trips → % P&L per trade.
    Sorts same-day events by action priority: SPLIT → BUY/SHORT → SELL/COVER.
    """
    def sort_key(t):
        dt = str(_tget(t, "tranDt", "date", "dt", default=""))[:10]
        typ = str(_tget(t, "type", "transType", "action", default="")).upper()
        return (dt, _TXN_ACTION_PRIORITY.get(typ, 3))

    lots: dict = defaultdict(deque)
    short_lots: dict = defaultdict(deque)
    pnl: list[float] = []

    def close_against(book, ticker, shares, price, short: bool):
        remaining = abs(shares)
        entry_cost = 0.0
        entry_shares = 0.0
        q = book[ticker]
        while remaining > 1e-9 and q:
            lot = q[0]
            take = min(lot[0], remaining)
            entry_cost += take * lot[1]
            entry_shares += take
            lot[0] -= take
            remaining -= take
            if lot[0] <= 1e-9:
                q.popleft()
        if entry_shares > 0 and entry_cost > 0:
            avg_entry = entry_cost / entry_shares
            ret = (price - avg_entry) / avg_entry * 100.0
            if math.isfinite(ret):
                pnl.append(-ret if short else ret)

    for t in sorted(trans, key=sort_key):
        typ = str(_tget(t, "type", "transType", "action", default="")).upper()
        ticker = str(_tget(t, "ticker", "symbol", default=""))
        shares = safe_float(_tget(t, "shares"), 0.0) or 0.0
        price = safe_float(_tget(t, "price"), 0.0) or 0.0
        if not ticker:
            continue
        if typ == "BUY" and shares != 0 and price > 0:
            lots[ticker].append([abs(shares), price])
        elif typ == "SELL" and price > 0:
            close_against(lots, ticker, shares, price, short=False)
        elif typ == "SHORT" and shares != 0 and price > 0:
            short_lots[ticker].append([abs(shares), price])
        elif typ == "COVER" and price > 0:
            close_against(short_lots, ticker, shares, price, short=True)
        elif typ == "SPLIT":
            note = str(_tget(t, "note", "notes", default=""))
            m = _SPLIT_RATIO_RE.search(note)
            for book in (lots, short_lots):
                if ticker not in book:
                    continue
                if m:
                    a, b = float(m.group(1)), float(m.group(2))
                    if a > 0 and b > 0:
                        for lot in book[ticker]:
                            lot[0] *= a / b
                            lot[1] *= b / a
                        continue
                book[ticker].clear()
    return pnl


def _max_losing_streaks_vectorized(losses_bool: np.ndarray) -> np.ndarray:
    """Compute the longest consecutive True run per row of a 2D boolean array (B, T)
    using vectorized NumPy run-length differencing (~100× faster than nested Python loops).
    """
    B, T = losses_bool.shape
    if B == 0 or T == 0:
        return np.zeros(B, dtype=np.int32)
    # Pad False at both ends of every row so every True run is bracketed by False sentinels
    padded = np.zeros((B, T + 2), dtype=bool)
    padded[:, 1:-1] = losses_bool
    flat_zeros = np.flatnonzero(~padded.ravel())
    row_width = T + 2
    run_lens = np.diff(flat_zeros) - 1
    # Each run belongs to the row of its left-bounding zero (excluding inter-row gaps which have len 0)
    run_rows = flat_zeros[:-1] // row_width
    out = np.zeros(B, dtype=np.int32)
    np.maximum.at(out, run_rows, run_lens.astype(np.int32))
    return out


def _pctiles(arr, qs=(5, 25, 50, 75, 95)):
    vals = np.percentile(arr, qs)
    return {f"p{q}": round(float(v), 4) for q, v in zip(qs, vals)}


class MonteCarloRequest(BaseModel):
    portfolio: list[float]
    benchmark: list[float]
    horizonYears: float = 5
    numPaths: int = 1000
    blockDays: int = 20
    simId: Optional[int] = None
    startDate: Optional[str] = None
    endDate: Optional[str] = None


@app.post("/api/montecarlo")
def monte_carlo(req: MonteCarloRequest):
    if req.simId:
        _assert_registered_strategy(req.simId)

    n_raw = min(len(req.portfolio), len(req.benchmark))
    p_raw = np.asarray(req.portfolio[:n_raw], dtype=np.float64)
    b_raw = np.asarray(req.benchmark[:n_raw], dtype=np.float64)
    # Paired filtering: never shift portfolio & benchmark dates out of sync!
    valid = np.isfinite(p_raw) & np.isfinite(b_raw) & (p_raw > 0.0) & (b_raw > 0.0)
    p = p_raw[valid]
    b = b_raw[valid]
    if len(p) < 260:
        raise HTTPException(status_code=400, detail="Need at least one year of valid daily equity data for Monte Carlo.")

    r_p = p[1:] / p[:-1] - 1.0
    r_b = b[1:] / b[:-1] - 1.0
    ret_valid = np.isfinite(r_p) & np.isfinite(r_b) & (r_p > -1.0) & (r_b > -1.0)
    r_p = r_p[ret_valid]
    r_b = r_b[ret_valid]

    years = min(max(float(req.horizonYears), 1.0), 20.0)
    block = int(min(max(int(req.blockDays), 5), 120))
    horizon = int(252 * years)
    num_paths = int(min(max(int(req.numPaths), 100), 2000))
    max_cells = 6_000_000
    if num_paths * horizon > max_cells:
        num_paths = max(100, max_cells // horizon)

    nret = len(r_p)
    if nret <= block:
        raise HTTPException(status_code=400, detail="Equity history too short for the chosen block size.")

    with _COMPUTE_SEM:
        rng = np.random.default_rng()
        nblocks = math.ceil(horizon / block)
        cols = np.unique(np.linspace(0, horizon - 1, 150).astype(int))

        # Chunked path simulation (200 paths/chunk) + no full paths_b matrix (~12 MiB peak vs ~288 MiB!)
        fan_samples = np.empty((num_paths, len(cols)), dtype=np.float64)
        terminal = np.empty(num_paths, dtype=np.float64)
        terminal_b = np.empty(num_paths, dtype=np.float64)
        max_dd = np.empty(num_paths, dtype=np.float64)

        chunk_size = 200
        block_offsets = np.arange(block, dtype=np.intp)[None, None, :]

        for start_i in range(0, num_paths, chunk_size):
            end_i = min(start_i + chunk_size, num_paths)
            c_n = end_i - start_i
            starts = rng.integers(0, nret - block + 1, size=(c_n, nblocks))
            idx = (starts[:, :, None] + block_offsets).reshape(c_n, -1)[:, :horizon]

            paths_p = np.cumprod(1.0 + r_p[idx], axis=1)
            fan_samples[start_i:end_i] = paths_p[:, cols]
            terminal[start_i:end_i] = np.maximum(paths_p[:, -1], 0.0)
            # Only terminal benchmark value is needed — avoids allocating a 48 MiB paths_b matrix!
            terminal_b[start_i:end_i] = np.maximum(np.prod(1.0 + r_b[idx], axis=1), 0.0)

            peaks = np.maximum.accumulate(paths_p, axis=1)
            dd_c = paths_p / np.where(peaks > 0.0, peaks, 1.0) - 1.0
            max_dd[start_i:end_i] = dd_c.min(axis=1) * 100.0
            del idx, paths_p, peaks, dd_c

        fan_q = np.percentile(fan_samples, [5, 25, 50, 75, 95], axis=0)
        del fan_samples

        fan = [
            {
                "years": round(float((c + 1) / 252.0), 3),
                "p5": round(float(fan_q[0, j]), 4),
                "p25": round(float(fan_q[1, j]), 4),
                "p50": round(float(fan_q[2, j]), 4),
                "p75": round(float(fan_q[3, j]), 4),
                "p95": round(float(fan_q[4, j]), 4),
            }
            for j, c in enumerate(cols)
        ]

        cagr = np.power(np.maximum(terminal, 0.0), 1.0 / years) - 1.0
        hist_counts, hist_edges = np.histogram(max_dd, bins=15)
        dd_hist = [
            {"bin": round(float((hist_edges[i] + hist_edges[i + 1]) / 2), 2), "count": int(c)}
            for i, c in enumerate(hist_counts)
        ]

        result: dict[str, Any] = {
            "numPaths": num_paths,
            "horizonYears": years,
            "blockDays": block,
            "fan": fan,
            "cagr": {**_pctiles(cagr * 100)},
            "terminalMultiple": {**_pctiles(terminal)},
            "maxDrawdown": {**_pctiles(max_dd)},
            "ddHistogram": dd_hist,
            "probLoss": round(float(np.mean(terminal < 1.0)), 4),
            "probUnderperformBench": round(float(np.mean(terminal < terminal_b)), 4),
            "probDDWorseThan": {
                str(th): round(float(np.mean(max_dd < -th)), 4) for th in (20, 30, 40, 50)
            },
        }

        # Trade-level bootstrap (chunked & vectorized losing streaks)
        if req.simId and req.startDate and req.endDate:
            try:
                trans = _fetch_transactions_cached(req.simId, req.startDate, req.endDate)
                trades = np.asarray(_round_trip_pnl(trans), dtype=np.float64)
                trades = trades[np.isfinite(trades)]
                if len(trades) >= 30:
                    nboot = 2000
                    boot_chunk = 250
                    means = np.empty(nboot, dtype=np.float64)
                    streaks = np.empty(nboot, dtype=np.int32)
                    for b0 in range(0, nboot, boot_chunk):
                        b1 = min(b0 + boot_chunk, nboot)
                        samples = rng.choice(trades, size=(b1 - b0, len(trades)), replace=True)
                        means[b0:b1] = samples.mean(axis=1)
                        streaks[b0:b1] = _max_losing_streaks_vectorized(samples < 0.0)
                        del samples
                    result["trades"] = {
                        "count": int(len(trades)),
                        "winRate": round(float(np.mean(trades > 0) * 100), 2),
                        "avgTradePct": round(float(trades.mean()), 3),
                        "expectancyCI": _pctiles(means, (5, 50, 95)),
                        "maxLosingStreak": _pctiles(streaks, (50, 95)),
                        "probNegativeExpectancy": round(float(np.mean(means < 0)), 4),
                    }
                else:
                    result["tradesNote"] = f"Only {len(trades)} closed round trips — need 30+ for meaningful trade-level stats."
            except HTTPException as he:
                result["tradesNote"] = f"Trade stats unavailable: {he.detail}"

    result["quota"] = QUOTA_STATE
    return result


class RollingWindowsRequest(BaseModel):
    dates: list[str]
    portfolio: list[float]
    benchmark: list[float]
    windowYears: int = 5


@app.post("/api/rolling-windows")
def rolling_windows(req: RollingWindowsRequest):
    n_raw = min(len(req.dates), len(req.portfolio), len(req.benchmark))
    p_raw = np.asarray(req.portfolio[:n_raw], dtype=np.float64)
    b_raw = np.asarray(req.benchmark[:n_raw], dtype=np.float64)
    valid = np.isfinite(p_raw) & np.isfinite(b_raw) & (p_raw > 0.0) & (b_raw > 0.0)
    dates = [req.dates[i] for i in range(n_raw) if valid[i]]
    p = p_raw[valid]
    b = b_raw[valid]
    n = len(p)

    years = min(max(int(req.windowYears), 1), 15)
    window = int(252 * years)
    if n < window + 20:
        raise HTTPException(
            status_code=400,
            detail=f"Backtest covers less than {years} years — shorten the window or lengthen the test period.",
        )

    with _COMPUTE_SEM:
        step = 5
        rows = []
        for i in range(0, n - window, step):
            j = i + window
            seg = p[i:j + 1]
            if seg[0] <= 0.0 or seg[-1] <= 0.0 or b[i] <= 0.0 or b[j] <= 0.0:
                continue
            cagr = (seg[-1] / seg[0]) ** (1.0 / years) - 1.0
            bench_cagr = (b[j] / b[i]) ** (1.0 / years) - 1.0
            peaks = np.maximum.accumulate(seg)
            max_dd = float((seg / np.where(peaks > 0.0, peaks, 1.0) - 1.0).min() * 100.0)
            if not (math.isfinite(cagr) and math.isfinite(bench_cagr) and math.isfinite(max_dd)):
                continue
            rows.append({
                "start": dates[i],
                "cagr": round(float(cagr * 100), 2),
                "benchCagr": round(float(bench_cagr * 100), 2),
                "maxDD": round(max_dd, 2),
            })

    if not rows:
        raise HTTPException(status_code=400, detail="No valid positive equity windows available.")

    cagrs = np.asarray([r["cagr"] for r in rows])
    dds = np.asarray([r["maxDD"] for r in rows])
    beat = np.asarray([r["cagr"] > r["benchCagr"] for r in rows])
    return {
        "windowYears": years,
        "windows": rows,
        "summary": {
            "count": len(rows),
            "medianCagr": round(float(np.median(cagrs)), 2),
            "worstCagr": round(float(cagrs.min()), 2),
            "bestCagr": round(float(cagrs.max()), 2),
            "pctNegative": round(float(np.mean(cagrs < 0) * 100), 1),
            "pctBeatBench": round(float(beat.mean() * 100), 1),
            "medianMaxDD": round(float(np.median(dds)), 2),
            "worstMaxDD": round(float(dds.min()), 2),
        },
    }


# ── Result processing ──────────────────────────────────────────────────────────

def safe_float(val, default=None):
    if val is None:
        return default
    try:
        f = float(val)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return default


def build_response(raw: dict, trials: int = 1, *, lightweight: bool = False) -> dict:
    daily_perf = raw.get("dailyPerf", {})
    dates = daily_perf.get("date", [])
    port_vals = daily_perf.get("ret", [])
    bench_vals = daily_perf.get("retBench", [])

    equity_curve = []
    for i, dt in enumerate(dates):
        port = safe_float(port_vals[i] if i < len(port_vals) else None)
        bench = safe_float(bench_vals[i] if i < len(bench_vals) else None)
        if dt and port is not None and bench is not None:
            equity_curve.append({
                "date": dt,
                "portfolio": port * 10.0,
                "benchmark": bench * 10.0,
            })

    if not lightweight:
        equity_curve = _add_drawdown(equity_curve)
        equity_curve = _add_rolling(equity_curve)
        annual_returns = _annual_returns(equity_curve)
    else:
        annual_returns = []

    stats = raw.get("stats", {})
    summary = raw.get("summary", {})
    quick_stats = summary.get("quickStats", {})
    general_info = summary.get("generalInfo", {})

    perf_stats = stats.get("perf", {}).get("returnPct", {})
    port_cagr = perf_stats.get("annualized", {}).get("model")
    bench_cagr = perf_stats.get("annualized", {}).get("bench")
    port_total = perf_stats.get("total", {}).get("model")
    bench_total = perf_stats.get("total", {}).get("bench")

    risk_weekly = stats.get("riskMeasurements", {}).get("weekly", {}).get("sinceInception", {})
    risk_daily = stats.get("riskMeasurements", {}).get("daily", {}).get("sinceInception", {})
    risk = risk_weekly if risk_weekly else risk_daily

    sharpe = risk.get("sharpeRatio", {}).get("model")
    sortino = risk.get("sortinoRatio", {}).get("model")
    max_drawdown = risk.get("maxDrawdown", {}).get("model")
    alpha = risk.get("alpha", {}).get("model")
    beta = risk.get("beta", {}).get("model")
    bench_sharpe = risk.get("sharpeRatio", {}).get("bench")
    bench_max_dd = risk.get("maxDrawdown", {}).get("bench")

    win_rate = quick_stats.get("overallWinnersPct")
    turnover = quick_stats.get("annualTurnover")

    realized_trades = stats.get("trading", {}).get("realized", {}).get("trades", {}).get("all", 0)
    unrealized_trades = stats.get("trading", {}).get("unrealized", {}).get("trades", {}).get("all", 0)
    realized_days = stats.get("trading", {}).get("realized", {}).get("avgDaysHeld", {}).get("all", 0.0) or 0.0
    unrealized_days = stats.get("trading", {}).get("unrealized", {}).get("avgDaysHeld", {}).get("all", 0.0) or 0.0

    total_trades = realized_trades + unrealized_trades
    if total_trades > 0:
        avg_holding_period = round((realized_trades * realized_days + unrealized_trades * unrealized_days) / total_trades, 1)
    else:
        avg_holding_period = None

    pos_cnts = daily_perf.get("posCnt", [])
    if pos_cnts:
        avg_holdings = round(float(np.mean(pos_cnts)), 1)
    else:
        avg_holdings = safe_float(general_info.get("noPos"))

    metrics = {
        "cagr":                      safe_float(port_cagr),
        "totalReturn":               safe_float(port_total),
        "sharpe":                    safe_float(sharpe),
        "sortino":                   safe_float(sortino),
        "maxDrawdown":               safe_float(max_drawdown),
        "maxDrawdownDays":           None,
        "alpha":                     safe_float(alpha),
        "beta":                      safe_float(beta),
        "winRate":                   safe_float(win_rate),
        "avgHoldingPeriod":          avg_holding_period,
        "turnover":                  safe_float(turnover),
        "benchCagr":                 safe_float(bench_cagr),
        "benchTotalReturn":          safe_float(bench_total),
        "benchMaxDrawdown":          safe_float(bench_max_dd),
        "benchSharpe":               safe_float(bench_sharpe),
        "numHoldings":               avg_holdings,
        "maxUnderperformanceMonths": None if lightweight else _max_underperformance_months(equity_curve),
    }

    surv = None
    if not lightweight:
        try:
            surv = survival.survival_stats(equity_curve, trials, metrics["turnover"], metrics["cagr"])
        except Exception as e:
            log.warning("survival stats failed: %s", e)

    return {
        "equityCurve": equity_curve,
        "annualReturns": annual_returns,
        "metrics": metrics,
        "survival": surv,
    }


def _max_underperformance_months(curve: list) -> Optional[float]:
    if not curve:
        return None
    has_rolling = any(p.get("rollingReturn") is not None for p in curve)

    max_streak = 0
    current_streak = 0
    best_start_idx = -1
    best_end_idx = -1

    for i, p in enumerate(curve):
        if has_rolling:
            r_port = p.get("rollingReturn")
            r_bench = p.get("rollingBenchReturn")
        else:
            r_port = p.get("portfolio")
            r_bench = p.get("benchmark")

        if r_port is None or r_bench is None:
            current_streak = 0
            continue

        if r_port < r_bench:
            current_streak += 1
            if current_streak > max_streak:
                max_streak = current_streak
                best_start_idx = i - current_streak + 1
                best_end_idx = i
        else:
            current_streak = 0

    if best_start_idx == -1 or best_end_idx == -1:
        return 0.0

    try:
        start_date = datetime.strptime(curve[best_start_idx]["date"], "%Y-%m-%d").date()
        end_date = datetime.strptime(curve[best_end_idx]["date"], "%Y-%m-%d").date()
        days = (end_date - start_date).days
        return round(days / 30.4375, 1)
    except Exception:
        return 0.0


def _add_drawdown(curve: list) -> list:
    if not curve:
        return curve
    peak = curve[0]["portfolio"]
    bench_peak = curve[0]["benchmark"]
    for p in curve:
        peak = max(peak, p["portfolio"])
        bench_peak = max(bench_peak, p["benchmark"])
        p["drawdown"] = round((p["portfolio"] - peak) / peak * 100, 4) if peak > 0 else 0.0
        p["benchDrawdown"] = round((p["benchmark"] - bench_peak) / bench_peak * 100, 4) if bench_peak > 0 else 0.0
    return curve


def _add_rolling(curve: list, window: int = 252) -> list:
    """Vectorized O(T) rolling 52-week Sharpe and return (no left-shift on zeros,
    and requires full 52-week window before emitting rolling 52-week Sharpe).
    """
    n = len(curve)
    if n == 0:
        return curve

    port_vals = np.asarray([p["portfolio"] for p in curve], dtype=np.float64)
    bench_vals = np.asarray([p["benchmark"] for p in curve], dtype=np.float64)

    # Index-aligned daily returns (0.0 on index 0 or zero prior price — NEVER shifts left!)
    port_rets = np.zeros(n, dtype=np.float64)
    if n > 1:
        prev = port_vals[:-1]
        valid = prev > 0.0
        port_rets[1:] = np.where(valid, (port_vals[1:] - prev) / np.where(valid, prev, 1.0), 0.0)
        port_rets[~np.isfinite(port_rets)] = 0.0

    # Prefix sums for O(T) rolling mean and variance over exact `window`-day slices
    cs = np.concatenate(([0.0], np.cumsum(port_rets)))
    cs2 = np.concatenate(([0.0], np.cumsum(port_rets * port_rets)))
    sqrt_252 = math.sqrt(252.0)

    for i, point in enumerate(curve):
        if i >= window:
            prev_port = port_vals[i - window]
            prev_bench = bench_vals[i - window]
            point["rollingReturn"] = round(float((port_vals[i] / prev_port - 1.0) * 100.0), 4) if prev_port > 0 else None
            point["rollingBenchReturn"] = round(float((bench_vals[i] / prev_bench - 1.0) * 100.0), 4) if prev_bench > 0 else None

            # Full `window` daily returns ending at i: indices [i - window + 1 .. i]
            s = cs[i + 1] - cs[i - window + 1]
            ss = cs2[i + 1] - cs2[i - window + 1]
            mean_r = s / window
            var_r = max((ss - (s * s) / window) / (window - 1), 0.0)
            std_r = math.sqrt(var_r)
            point["rollingSharp"] = round(mean_r / std_r * sqrt_252, 4) if std_r > 1e-10 else None
        else:
            point["rollingReturn"] = None
            point["rollingBenchReturn"] = None
            point["rollingSharp"] = None

    return curve


def _annual_returns(curve: list) -> list:
    """Calendar-year returns anchored to prior year's final close (preserves Dec 31 → Jan 2)."""
    if not curve:
        return []
    yearly: dict[str, list[dict]] = defaultdict(list)
    for p in curve:
        yearly[str(p["date"])[:4]].append(p)

    result = []
    prev_close: Optional[dict] = None
    for year in sorted(yearly.keys()):
        pts = yearly[year]
        start_pt = prev_close if prev_close is not None else pts[0]
        end_pt = pts[-1]
        prev_close = end_pt
        if start_pt is end_pt:
            continue
        sp, ep = start_pt["portfolio"], end_pt["portfolio"]
        sb, eb = start_pt["benchmark"], end_pt["benchmark"]
        if sp <= 0 or sb <= 0:
            continue
        p_ret = (ep / sp - 1.0) * 100.0
        b_ret = (eb / sb - 1.0) * 100.0
        if not (math.isfinite(p_ret) and math.isfinite(b_ret)):
            continue
        result.append({
            "year": year,
            "portfolio": round(p_ret, 2),
            "benchmark": round(b_ret, 2),
        })
    return result


# ── Static file serving (production) ─────────────────────────────────────────

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
