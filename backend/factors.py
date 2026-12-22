"""Fama-French factor attribution: is the backtest alpha, or repackaged beta?

Regresses the strategy's daily excess returns on CAPM / FF3 / Carhart-4 / FF5 / FF5+Mom
using the Ken French data library, with Newey-West (HAC) standard errors. numpy only.

Hardened against:
  - Unbounded remote downloads / cross-host redirects / HTTP downgrades (10 MB cap)
  - Zip bombs (25 MB decompressed byte cap, verified while streaming)
  - Refresh-spam DoS (5-minute cooldown on forced external refresh)
  - Ken French missing-value sentinels (-99.99 / -999)
  - Collinear/singular X'X matrices (pseudoinverse instead of np.linalg.inv)
  - Non-finite JSON values (r2=NaN, etc.)
  - Oversized GCS payloads (trimmed to >= 1999-01-01 and stored compact)
"""

from __future__ import annotations

import io
import logging
import math
import threading
import time
import zipfile
from typing import Optional
from urllib.parse import urlparse

import numpy as np
import requests

import storage

log = logging.getLogger(__name__)

KF_HOST = "mba.tuck.dartmouth.edu"
KF_BASE = f"https://{KF_HOST}/pages/faculty/ken.french/ftp/"
KF_FILES = {
    "ff5": "F-F_Research_Data_5_Factors_2x3_daily_CSV.zip",
    "mom": "F-F_Momentum_Factor_daily_CSV.zip",
}
FACTOR_COLS = ["Mkt-RF", "SMB", "HML", "RMW", "CMA", "Mom", "RF"]
MODELS = {
    "CAPM": ["Mkt-RF"],
    "FF3": ["Mkt-RF", "SMB", "HML"],
    "Carhart-4": ["Mkt-RF", "SMB", "HML", "Mom"],
    "FF5": ["Mkt-RF", "SMB", "HML", "RMW", "CMA"],
    "FF5+Mom": ["Mkt-RF", "SMB", "HML", "RMW", "CMA", "Mom"],
}
FACTOR_TTL_DAYS = 7
MIN_FACTOR_DATE = "1999-01-01"  # P123 history starts in 1999 (cuts JSON 1.87 MiB -> ~350 KiB)
_STORE_KEY = "ff_factors_daily"

_MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024   # 10 MB compressed cap
_MAX_UNZIPPED_BYTES = 25 * 1024 * 1024   # 25 MB decompressed cap
_MAX_REDIRECTS = 3
_REFRESH_COOLDOWN_SEC = 300.0

_MEM_LOCK = threading.Lock()
_MEM: dict = {}  # process-local copy + last refresh timestamp
_HTTP = requests.Session()


# ── Fetch / parse / cache ────────────────────────────────────────────────────

def _download(name: str) -> bytes:
    """Download a Ken French ZIP over HTTPS with strict host/size caps."""
    url = KF_BASE + name
    for _ in range(_MAX_REDIRECTS + 1):
        parsed = urlparse(url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != KF_HOST:
            raise ValueError(f"Blocked non-HTTPS or off-host factor URL: {url}")

        with _HTTP.get(url, timeout=30, stream=True, allow_redirects=False) as r:
            if r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("Location")
                if not loc:
                    raise ValueError("Redirect without Location header")
                url = requests.compat.urljoin(url, loc)
                continue
            r.raise_for_status()
            cl = r.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > _MAX_DOWNLOAD_BYTES:
                raise ValueError(f"Factor archive exceeds {_MAX_DOWNLOAD_BYTES} byte limit")

            buf = bytearray()
            for chunk in r.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > _MAX_DOWNLOAD_BYTES:
                    raise ValueError(f"Factor archive exceeded {_MAX_DOWNLOAD_BYTES} byte limit")
            return bytes(buf)

    raise ValueError("Too many redirects fetching Ken French factor archive")


def _safe_read_first_zip_member(blob: bytes) -> str:
    """Safely decompress the first ZIP entry with a strict streaming byte cap."""
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if not infos:
            raise ValueError("Ken French ZIP archive is empty")
        target = infos[0]
        if target.file_size > _MAX_UNZIPPED_BYTES:
            raise ValueError(f"Decompressed factor CSV exceeds {_MAX_UNZIPPED_BYTES} byte limit")
        out = bytearray()
        with z.open(target, "r") as zf:
            while True:
                chunk = zf.read(65536)
                if not chunk:
                    break
                out.extend(chunk)
                if len(out) > _MAX_UNZIPPED_BYTES:
                    raise ValueError(f"Decompressed factor CSV exceeded {_MAX_UNZIPPED_BYTES} byte limit")
    return out.decode("latin-1")


def _parse_daily(blob: bytes) -> tuple[list[str], list[str], list[list[float]]]:
    """Ken French CSV: prose header, then rows `YYYYMMDD,v1,v2,...` (percent).
    Returns (dates, column names, rows in decimal), excluding missing-value sentinels (-99.99 / -999).
    """
    raw = _safe_read_first_zip_member(blob)
    header: Optional[list[str]] = None
    dates, rows = [], []
    for line in raw.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        key = parts[0]
        if not (key.isdigit() and len(key) == 8):
            if header is None and key == "" and any(parts[1:]):
                header = [p for p in parts[1:] if p]
            continue
        try:
            raw_pcts = [float(p) for p in parts[1:] if p != ""]
        except ValueError:
            continue
        if not header or len(raw_pcts) < len(header):
            continue
        vals_pct = raw_pcts[: len(header)]
        # Ken French encodes missing daily values as -99.99 or -999.
        if any((not math.isfinite(v)) or v <= -99.0 for v in vals_pct):
            continue
        iso = f"{key[:4]}-{key[4:6]}-{key[6:]}"
        if iso < MIN_FACTOR_DATE:
            continue
        dates.append(iso)
        rows.append([v / 100.0 for v in vals_pct])
    if not header or not rows:
        raise ValueError("could not parse Ken French CSV")
    return dates, header, rows


def _fetch_all() -> dict:
    d5, h5, r5 = _parse_daily(_download(KF_FILES["ff5"]))
    dm, hm, rm = _parse_daily(_download(KF_FILES["mom"]))
    mom_by_date = {d: r[0] for d, r in zip(dm, rm)}  # first column is Mom
    cols = {c: [] for c in FACTOR_COLS}
    dates = []
    idx = {h: i for i, h in enumerate(h5)}
    for d, r in zip(d5, r5):
        if d not in mom_by_date:
            continue
        dates.append(d)
        for c in ("Mkt-RF", "SMB", "HML", "RMW", "CMA", "RF"):
            cols[c].append(round(r[idx[c]], 6))
        cols["Mom"].append(round(mom_by_date[d], 6))
    return {"fetchedAt": time.time(), "dates": dates, "cols": cols}


def load_factors(force_refresh: bool = False) -> tuple[Optional[dict], dict]:
    """Return (factor table, meta). Enforces cooldown on forced external refresh."""
    now = time.time()
    with _MEM_LOCK:
        data = _MEM.get("data")
        last_attempt = float(_MEM.get("lastRefreshAttempt", 0.0))

    if data is None:
        data = storage.load_json(_STORE_KEY, None)
        if data:
            # Auto-trim & compact legacy pre-1999 cache blobs (1.87 MiB -> ~350 KiB)
            dates = data.get("dates") or []
            if dates and dates[0] < MIN_FACTOR_DATE:
                cutoff = next((i for i, d in enumerate(dates) if d >= MIN_FACTOR_DATE), len(dates))
                trimmed = {
                    "fetchedAt": data.get("fetchedAt", now),
                    "dates": dates[cutoff:],
                    "cols": {k: v[cutoff:] for k, v in (data.get("cols") or {}).items()},
                }
                data = trimmed
                try:
                    storage.save_json(_STORE_KEY, data, compact=True)
                except Exception as e:
                    log.warning("Could not persist trimmed factor cache: %s", e)
            with _MEM_LOCK:
                _MEM["data"] = data

    age_days = (now - data["fetchedAt"]) / 86400.0 if data and "fetchedAt" in data else None
    meta = {
        "source": "cache",
        "ageDays": round(age_days, 1) if age_days is not None else None,
        "lastDate": data["dates"][-1] if data and data.get("dates") else None,
        "refreshError": None,
    }

    if data and not force_refresh and age_days is not None and age_days < FACTOR_TTL_DAYS:
        return data, meta

    if data and force_refresh and (now - last_attempt) < _REFRESH_COOLDOWN_SEC:
        meta["refreshError"] = "Refresh throttled (cooldown active) — serving cached factors."
        return data, meta

    with _MEM_LOCK:
        _MEM["lastRefreshAttempt"] = now

    try:
        fresh = _fetch_all()
        storage.save_json(_STORE_KEY, fresh, compact=True)
        with _MEM_LOCK:
            _MEM["data"] = fresh
        return fresh, {
            "source": "fresh",
            "ageDays": 0.0,
            "lastDate": fresh["dates"][-1],
            "refreshError": None,
        }
    except Exception as e:
        log.warning("Ken French factor refresh failed: %s", e)
        meta["refreshError"] = "Factor refresh failed — serving cached data."
        return data, meta


# ── Regression (Newey-West HAC) ──────────────────────────────────────────────

def _auto_lags(n: int) -> int:
    return int(math.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))


def _norm_sf(x: float) -> float:
    return 0.5 * math.erfc(x / math.sqrt(2.0))


def _finite_round(v: float, ndigits: int) -> Optional[float]:
    return round(float(v), ndigits) if math.isfinite(float(v)) else None


def ols_hac(y: np.ndarray, X: np.ndarray, lags: Optional[int] = None) -> dict:
    n, k = X.shape
    if n <= k + 2:
        raise ValueError("too few observations")
    if lags is None:
        lags = _auto_lags(n)
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ beta
    # Pseudoinverse handles collinear or zero-variance columns without LinAlgError.
    xtx_inv = np.linalg.pinv(X.T @ X)
    h = X * resid[:, None]
    S = h.T @ h
    for lag in range(1, lags + 1):
        w = 1.0 - lag / (lags + 1.0)
        G = h[lag:].T @ h[:-lag]
        S += w * (G + G.T)
    cov = xtx_inv @ S @ xtx_inv
    se = np.sqrt(np.maximum(np.diag(cov), 0.0))
    t = np.where(se > 1e-15, beta / np.where(se > 1e-15, se, 1.0), np.nan)
    tss = float(((y - y.mean()) ** 2).sum())
    r2 = 1.0 - float((resid ** 2).sum()) / tss if tss > 1e-15 else float("nan")
    return {"beta": beta, "se": se, "t": t, "r2": r2, "n": n, "lags": lags}


def attribute(equity_curve: list[dict], factors: dict) -> dict:
    """Run every model on the strategy's daily excess returns. Alphas annualized (×252), %."""
    fdates = factors.get("dates") or []
    fidx = {d: i for i, d in enumerate(fdates)}
    cols = factors.get("cols") or {}

    pts = [
        p for p in equity_curve
        if p.get("portfolio") is not None and math.isfinite(float(p["portfolio"])) and float(p["portfolio"]) > 0
    ]
    rets, dates = [], []
    for a, b in zip(pts[:-1], pts[1:]):
        pa, pb = float(a["portfolio"]), float(b["portfolio"])
        if pa > 0 and pb > 0:
            r_val = pb / pa - 1.0
            if math.isfinite(r_val):
                rets.append(r_val)
                dates.append(str(b["date"])[:10])

    keep = [i for i, d in enumerate(dates) if d in fidx]
    if len(keep) < 60:
        raise ValueError(
            f"only {len(keep)} backtest days overlap the factor data "
            f"(factor data ends {fdates[-1] if fdates else '?'})"
        )
    y_all = np.array([rets[i] for i in keep], dtype=np.float64)
    rows = [fidx[dates[i]] for i in keep]
    F = {c: np.array([cols[c][r] for r in rows], dtype=np.float64) for c in FACTOR_COLS}
    y = y_all - F["RF"]

    out = []
    for name, facs in MODELS.items():
        X = np.column_stack([np.ones(len(y))] + [F[c] for c in facs])
        r = ols_hac(y, X)
        alpha_ann = float(r["beta"][0]) * 252.0 * 100.0
        t0 = float(r["t"][0])
        out.append({
            "model": name,
            "alphaAnn": _finite_round(alpha_ann, 2) or 0.0,
            "alphaT": _finite_round(t0, 2),
            "alphaP": _finite_round(2.0 * _norm_sf(abs(t0)), 4) if math.isfinite(t0) else None,
            "r2": _finite_round(r["r2"], 3),
            "loadings": [
                {
                    "factor": c,
                    "beta": _finite_round(float(r["beta"][i + 1]), 3) or 0.0,
                    "t": _finite_round(float(r["t"][i + 1]), 2),
                }
                for i, c in enumerate(facs)
            ],
        })
    richest = out[-1]
    return {
        "n": int(len(y)),
        "years": round(len(y) / 252.0, 2),
        "startDate": dates[keep[0]],
        "endDate": dates[keep[-1]],
        "unmatchedDays": int(len(dates) - len(keep)),
        "models": out,
        "alphaSurvives": bool(
            richest["alphaT"] is not None
            and abs(richest["alphaT"]) >= 1.96
            and richest["alphaAnn"] > 0
        ),
        "richestModel": richest["model"],
    }
