"""
Comprehensive Phase 2 + 3 adversarial-hardening unit tests for P123 Strategy Lab.
Runs with pure stdlib unittest:
    backend/.venv/bin/python -m unittest discover -s backend/tests -v
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import requests
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from fastapi import HTTPException
from google.api_core.exceptions import NotFound, PreconditionFailed
from pydantic import ValidationError

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

os.environ.pop("GCS_BUCKET", None)
os.environ.pop("K_SERVICE", None)

import auth  # noqa: E402
import factors  # noqa: E402
import main  # noqa: E402
import pbo  # noqa: E402
import storage  # noqa: E402
import survival  # noqa: E402


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_es256_jwk_and_signer(kid: str = "lab-kid-1"):
    priv = ec.generate_private_key(ec.SECP256R1())
    nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "alg": "ES256",
        "use": "sig",
        "kid": kid,
        "x": _b64u(nums.x.to_bytes(32, "big")),
        "y": _b64u(nums.y.to_bytes(32, "big")),
    }

    def sign(claims: dict) -> str:
        header = {"alg": "ES256", "typ": "JWT", "kid": kid}
        h_b64 = _b64u(json.dumps(header, separators=(",", ":")).encode())
        p_b64 = _b64u(json.dumps(claims, separators=(",", ":")).encode())
        signing_input = f"{h_b64}.{p_b64}".encode("ascii")
        der_sig = priv.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der_sig)
        raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return f"{h_b64}.{p_b64}.{_b64u(raw_sig)}"

    return jwk, sign


def _asgi_request(app, method: str, path: str, headers: dict[str, str] | None = None, body: bytes = b""):
    hdrs = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    if not any(k == b"host" for k, _ in hdrs):
        hdrs.append((b"host", b"testserver"))
    qs = b""
    if "?" in path:
        path, qs_str = path.split("?", 1)
        qs = qs_str.encode("latin-1")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": qs,
        "headers": hdrs,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent_body = False
    status_code = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
            for k, v in message.get("headers", []):
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    asyncio.run(app(scope, receive, send))
    return status_code, resp_headers, b"".join(chunks)


class FakeResponse:
    def __init__(self, status_code: int = 200, payload=None, headers: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = text or (json.dumps(payload) if payload is not None else "")
        self.ok = 200 <= status_code < 300

    def json(self):
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")


class TestAuthCSRFAndPolicyGates(unittest.TestCase):
    def setUp(self):
        auth._certs_cache = {}
        auth._certs_expires_at = 0.0

    def test_iap_middleware_enforces_audience_allowlist_and_caching(self):
        jwk, sign = _make_es256_jwk_and_signer("kid-a")
        aud = "/projects/123456789012/locations/us-central1/services/p123-service"
        now = int(time.time())
        valid_tok = sign({
            "iss": "https://cloud.google.com/iap",
            "aud": aud,
            "email": "owner@example.com",
            "iat": now - 5,
            "exp": now + 300,
        })
        wrong_email_tok = sign({
            "iss": "https://cloud.google.com/iap",
            "aud": aud,
            "email": "intruder@example.com",
            "iat": now - 5,
            "exp": now + 300,
        })
        fetches = []

        def fake_get(url, timeout=10):
            fetches.append(url)
            return FakeResponse(200, {"keys": [jwk]}, headers={"Cache-Control": "max-age=1800"})

        with patch.object(auth, "is_cloud_mode", return_value=True), \
             patch.object(auth, "get_iap_audience", return_value=aud), \
             patch.object(auth, "get_allowed_emails", return_value=frozenset({"owner@example.com"})), \
             patch.object(auth._http, "get", side_effect=fake_get):

            # Missing IAP header -> 401
            code, _, _ = _asgi_request(main.app, "GET", "/api/quota")
            self.assertEqual(code, 401)

            # Valid IAP JWT -> 200 and cached certs (1 fetch total)
            code, hdrs, _ = _asgi_request(
                main.app, "GET", "/api/quota",
                headers={"X-Goog-IAP-JWT-Assertion": valid_tok},
            )
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("x-frame-options"), "DENY")
            self.assertIn("script-src 'self'", hdrs.get("content-security-policy", ""))
            self.assertEqual(len(fetches), 1)

            code, _, _ = _asgi_request(
                main.app, "GET", "/api/quota",
                headers={"X-Goog-IAP-JWT-Assertion": valid_tok},
            )
            self.assertEqual(code, 200)
            self.assertEqual(len(fetches), 1)

            # Wrong email -> 403
            code, _, _ = _asgi_request(
                main.app, "GET", "/api/quota",
                headers={"X-Goog-IAP-JWT-Assertion": wrong_email_tok},
            )
            self.assertEqual(code, 403)

            # /health exempt from IAP auth
            code, _, _ = _asgi_request(main.app, "GET", "/health")
            self.assertEqual(code, 200)

        # Missing IAP_AUDIENCE in cloud mode fails closed (503)
        with patch.object(auth, "is_cloud_mode", return_value=True), \
             patch.object(auth, "get_iap_audience", return_value=None), \
             patch.object(auth, "get_allowed_emails", return_value=frozenset({"owner@example.com"})):
            code, _, _ = _asgi_request(
                main.app, "GET", "/api/quota",
                headers={"X-Goog-IAP-JWT-Assertion": valid_tok},
            )
            self.assertEqual(code, 503)

    def test_csrf_live_edit_gate_idor_and_validation(self):
        # Missing X-Requested-With on mutating /api/* -> 403
        code, _, _ = _asgi_request(main.app, "POST", "/api/perturb/cancel")
        self.assertEqual(code, 403)

        # Cross-site Sec-Fetch-Site -> 403
        code, _, _ = _asgi_request(
            main.app, "POST", "/api/perturb/cancel",
            headers={"Sec-Fetch-Site": "cross-site", "X-Requested-With": "fetch"},
        )
        self.assertEqual(code, 403)

        # Live strategy edits disabled by default -> 403
        with patch.object(main, "ALLOW_LIVE_STRATEGY_EDITS", False):
            req = main.StrategyUpdateRequest(
                universe="SP500", rankingSystem="R", buyRules=["1"], sellRules=["0"], holdings=10, rebalFreq="Every Week"
            )
            with self.assertRaises(HTTPException) as ctx:
                main.update_strategy_trading_system_api(999999, req)
            self.assertEqual(ctx.exception.status_code, 403)

        # Unregistered strategy ID -> 403 IDOR guard
        with patch.object(main, "_load_strategies_list", return_value=[{"id": 100, "name": "S"}]), \
             patch.object(main, "_load_settings", return_value={"shadowSimId": 200, "shadowSimIdStatic": None}):
            with self.assertRaises(HTTPException) as ctx:
                main._assert_registered_strategy(999999)
            self.assertEqual(ctx.exception.status_code, 403)

        # Fail closed on /api/backtest when no shadow sim configured
        with patch.object(main, "_load_strategies_list", return_value=[{"id": 100, "name": "S"}]), \
             patch.object(main, "_load_settings", return_value={"shadowSimId": None, "shadowSimIdStatic": None}), \
             patch.object(main, "p123_get", return_value={"tradingSystem": {"rebalance": {"sizingMethod": "DYNAMIC"}}}):
            with self.assertRaises(HTTPException) as ctx:
                main.run_backtest(main.BacktestRequest(strategyId=100, startDate="2020-01-01", endDate="2025-01-01"))
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("shadow sim", ctx.exception.detail.lower())

        # holdings=0 and quotaFloor < 100 rejected by Pydantic
        with self.assertRaises(ValidationError):
            main.BacktestRequest(strategyId=100, startDate="2020-01-01", endDate="2025-01-01", holdings=0)
        with self.assertRaises(ValidationError):
            main.PerturbStartRequest(runs=[], quotaFloor=50)

        # Autocomplete returns cached raw bytes with 24h Cache-Control
        code, hdrs, _ = _asgi_request(main.app, "GET", "/api/autocomplete")
        self.assertEqual(code, 200)
        self.assertIn("max-age=86400", hdrs.get("cache-control", ""))


class TestStorageAndFactorsHardening(unittest.TestCase):
    def test_storage_key_validation_and_gcs_optimistic_retry(self):
        with self.assertRaises(ValueError):
            storage.load_json("../secrets", None)
        with self.assertRaises(ValueError):
            storage.save_json("a/b", {})

        # Simulate GCS generation conflict on first attempt, success on second
        fake_blob = MagicMock()
        fake_blob.generation = 42
        fake_blob.download_as_text.side_effect = ['{"count": 1}', '{"count": 2}']
        fake_blob.upload_from_string.side_effect = [PreconditionFailed("stale"), None]
        fake_bucket = MagicMock()
        fake_bucket.blob.return_value = fake_blob

        storage.clear_cache()
        with patch.object(storage, "_GCS_BUCKET", "test-bucket"), \
             patch.object(storage, "_bucket", return_value=fake_bucket):
            out = storage.update_json("counter", {"count": 0}, lambda d: {"count": d["count"] + 1})
        self.assertEqual(out, {"count": 3})
        self.assertEqual(fake_blob.upload_from_string.call_count, 2)
        # Never calls blob.exists()!
        fake_blob.exists.assert_not_called()

        # NotFound returns default directly
        missing_blob = MagicMock()
        missing_blob.download_as_text.side_effect = NotFound("gone")
        fake_bucket.blob.return_value = missing_blob
        storage.clear_cache()
        with patch.object(storage, "_GCS_BUCKET", "test-bucket"), \
             patch.object(storage, "_bucket", return_value=fake_bucket):
            self.assertEqual(storage.load_json("missing_key", {"x": 1}), {"x": 1})

    def test_factors_zip_cap_sentinel_filter_and_collinear_pinv(self):
        # Build a small valid ZIP with pre-1999 row, -99.99 sentinel row, and valid >= 1999 row
        csv_body = (
            "Ken French header prose\n"
            ",Mkt-RF,SMB,HML,RMW,CMA,RF\n"
            "19900102,0.5,0.1,0.2,0.1,0.0,0.01\n"
            "20240102,-99.99,0.1,0.2,0.1,0.0,0.01\n"
            "20240103,1.0,0.2,-0.1,0.3,0.1,0.02\n"
        )
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("ff.csv", csv_body.encode("latin-1"))
        zbytes = zbuf.getvalue()

        dates, hdr, rows = factors._parse_daily(zbytes)
        self.assertEqual(dates, ["2024-01-03"])
        self.assertAlmostEqual(rows[0][0], 0.01, places=6)

        # Zip bomb cap enforced
        with patch.object(factors, "_MAX_UNZIPPED_BYTES", 50):
            with self.assertRaises(ValueError):
                factors._safe_read_first_zip_member(zbytes)

        # Collinear X and constant y do NOT raise LinAlgError or produce NaN r2
        n = 100
        x = np.linspace(0, 1, n)
        X_collinear = np.column_stack([np.ones(n), x, x])
        res = factors.ols_hac(np.ones(n) * 0.01, X_collinear)
        self.assertTrue(np.all(np.isfinite(res["beta"])))
        self.assertIsNone(factors._finite_round(res["r2"], 3))


class TestMathPerformanceAndReliability(unittest.TestCase):
    def test_pbo_midrank_ties_zero_variance_and_speed(self):
        # 1. Identical tied columns must yield neutral medianRank=0.5 (not biased PBO=1.0)
        rng = np.random.default_rng(7)
        base = rng.normal(0.0005, 0.01, size=(200, 1))
        tied = np.repeat(base, 10, axis=1)
        res_tied = pbo.cscv(tied, splits=8)
        self.assertAlmostEqual(res_tied["medianRank"], 0.5, places=3)
        self.assertAlmostEqual(res_tied["medianLogit"], 0.0, places=3)

        # 2. All-zero returns must NOT emit -inf
        zeros = np.zeros((100, 5))
        res_zero = pbo.cscv(zeros, splits=6)
        self.assertEqual(res_zero["meanOosSharpeOfWinnerAnn"], 0.0)

        # 3. Genuine alpha vs overfit detection + speed benchmark
        real = rng.normal(0, 0.01, size=(800, 30))
        real[:, 0] += 0.004
        self.assertLess(pbo.cscv(real, splits=10)["pbo"], 0.10)

        t0 = time.monotonic()
        big = rng.normal(0, 0.01, size=(1200, 100))
        res_big = pbo.cscv(big, splits=16)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.5)
        self.assertGreater(res_big["nCombos"], 10_000)

    def test_survival_trials_cap_and_breakeven_units(self):
        # Huge trials count must clamp cleanly without ValueError in norm_ppf
        out = survival.dsr_block(0.08, 500, 0.0, 3.0, trials=10**18)
        self.assertEqual(out["trials"], survival.MAX_TRIALS)
        self.assertIsNotNone(out["dsr"])

        # 10% CAGR with 100% one-way turnover => 500 bps one-way, 1000 bps round-trip
        rng = np.random.default_rng(3)
        eq = [{"date": f"2024-01-{i+1:02d}", "portfolio": float(100 * np.exp(0.0004 * i + 0.005 * rng.normal()))} for i in range(120)]
        st = survival.survival_stats(eq, trials=5, turnover_pct=100.0, cagr_pct=10.0)
        self.assertIsNotNone(st)
        self.assertAlmostEqual(st["breakevenBps"], 500.0, places=1)
        self.assertAlmostEqual(st["breakevenRoundTripBps"], 1000.0, places=1)

    def test_vectorized_losing_streaks_and_chunked_monte_carlo(self):
        rng = np.random.default_rng(42)
        losses = rng.random((120, 80)) < 0.45
        vec = main._max_losing_streaks_vectorized(losses)
        ref = []
        for row in losses:
            run = best = 0
            for flag in row:
                run = run + 1 if flag else 0
                best = max(best, run)
            ref.append(best)
        np.testing.assert_array_equal(vec, np.array(ref, dtype=np.int32))

        # Paired Monte Carlo handles zero/NaN values without shifting dates or returning NaN
        p = [100.0 * (1.0005 ** i) for i in range(320)]
        b = [100.0 * (1.0003 ** i) for i in range(320)]
        p[50] = 0.0          # dropped together with b[50]
        b[100] = float("nan")  # dropped together with p[100]
        mc = main.monte_carlo(main.MonteCarloRequest(portfolio=p, benchmark=b, horizonYears=3, numPaths=250, blockDays=10))
        self.assertEqual(mc["numPaths"], 250)
        self.assertTrue(all(np.isfinite(v) for v in mc["cagr"].values()))

    def test_rolling_annual_and_round_trip_accounting(self):
        # 1. _add_rolling: zero price does NOT shift returns left; requires full window for rollingSharp
        curve = [{"date": f"2024-01-01", "portfolio": 100.0 + i, "benchmark": 100.0 + i} for i in range(260)]
        curve[5]["portfolio"] = 0.0
        out = main._add_rolling(curve, window=252)
        self.assertIsNone(out[10]["rollingSharp"])
        self.assertIsNotNone(out[252]["rollingSharp"])

        # 2. _annual_returns includes Dec 31 -> Jan 2 jump in year 2
        yr_curve = [
            {"date": "2023-01-03", "portfolio": 100.0, "benchmark": 100.0},
            {"date": "2023-12-29", "portfolio": 110.0, "benchmark": 105.0},
            {"date": "2024-01-02", "portfolio": 121.0, "benchmark": 105.0},  # +10% overnight gap on Jan 2!
            {"date": "2024-12-31", "portfolio": 121.0, "benchmark": 105.0},
        ]
        ann = main._annual_returns(yr_curve)
        self.assertEqual(ann[0]["year"], "2023")
        self.assertAlmostEqual(ann[0]["portfolio"], 10.0, places=2)
        self.assertEqual(ann[1]["year"], "2024")
        self.assertAlmostEqual(ann[1]["portfolio"], 10.0, places=2)  # 121/110 - 1 = +10% (not 0%!)

        # 3. _round_trip_pnl sorts same-day SPLIT -> BUY -> SELL even when input is newest-first
        txns = [
            {"tranDt": "2024-06-03", "ticker": "XYZ", "type": "SELL", "shares": 20, "price": 60.0},
            {"tranDt": "2024-06-03", "ticker": "XYZ", "type": "SPLIT", "note": "2:1 split"},
            {"tranDt": "2024-05-01", "ticker": "XYZ", "type": "BUY", "shares": 10, "price": 100.0},
        ]
        # After 2:1 split: 10 @ 100 -> 20 @ 50; sell 20 @ 60 => +20.0%
        pnl = main._round_trip_pnl(txns)
        self.assertEqual(len(pnl), 1)
        self.assertAlmostEqual(pnl[0], 20.0, places=4)

    def test_p123_401_retry_trans_cache_invalidation_and_classify_safety(self):
        # 1. _p123_request invalidates token on 401 and retries once
        main._TOKEN_CACHE["token"] = "stale-tok"
        main._TOKEN_CACHE["expiry"] = time.time() + 3600
        calls = []

        def fake_req(method, url, headers=None, json=None, params=None, timeout=120):
            calls.append(headers["Authorization"])
            if len(calls) == 1:
                return FakeResponse(401, {"message": "expired"})
            return FakeResponse(200, {"ok": True, "quotaRemaining": 900})

        with patch.object(main._P123_HTTP, "request", side_effect=fake_req), \
             patch.object(main, "_bearer_token", side_effect=["stale-tok", "fresh-tok"]):
            res = main.p123_get("/ping")
        self.assertEqual(res["ok"], True)
        self.assertEqual(calls, ["Bearer stale-tok", "Bearer fresh-tok"])

        # RequestException maps cleanly to HTTP 502 (not 500)
        with patch.object(main._P123_HTTP, "request", side_effect=requests.ConnectionError("down")), \
             patch.object(main, "_bearer_token", return_value="tok"):
            with self.assertRaises(HTTPException) as ctx:
                main.p123_get("/ping")
            self.assertEqual(ctx.exception.status_code, 502)

        # 2. _classify_strategy transient error is NOT cached or persisted
        main.STRATEGY_CACHE.pop("777", None)
        with patch.object(main, "p123_get", side_effect=HTTPException(status_code=502, detail="down")):
            entry, ok = main._classify_strategy("777", "Fallback")
        self.assertFalse(ok)
        self.assertNotIn("777", main.STRATEGY_CACHE)

        # 3. _build_rebal_params preserves useMargin
        rp = main._build_rebal_params("DYNAMIC", 12, "Every Week", {"useMargin": True})
        self.assertTrue(rp["useMargin"])
        self.assertEqual(rp["numPos"], 12)

        # 4. _TRANS_CACHE reused by /transactions and invalidated on _run_rerun
        main._TRANS_CACHE.clear()
        with patch.object(main, "_load_strategies_list", return_value=[{"id": 55, "name": "S"}]), \
             patch.object(main, "_load_settings", return_value={"shadowSimId": 55, "shadowSimIdStatic": None}), \
             patch.object(main, "p123_get", return_value={"trans": [{"ticker": "A"}]}) as mock_get:
            r1 = main.get_strategy_transactions(55, "2024-01-01", "2024-12-31")
            r2 = main.get_strategy_transactions(55, "2024-01-01", "2024-12-31")
            self.assertEqual(mock_get.call_count, 1)
            self.assertEqual(r1["trans"], r2["trans"])
            main._invalidate_trans_cache(55)
            main.get_strategy_transactions(55, "2024-01-01", "2024-12-31")
            self.assertEqual(mock_get.call_count, 2)

    def test_legacy_pre1999_factors_auto_trimmed_and_gcs_saves_compact(self):
        legacy = {
            "fetchedAt": 1e12,  # fresh timestamp so no network refresh happens
            "dates": ["1963-07-01", "1998-12-31", "1999-01-04", "2026-12-18"],
            "cols": {
                c: [0.001, 0.002, 0.003, 0.004]
                for c in ("Mkt-RF", "SMB", "HML", "RMW", "CMA", "RF", "Mom")
            },
        }
        saved = []
        factors._MEM["data"] = None
        with patch.object(factors.storage, "load_json", return_value=legacy), \
             patch.object(factors.storage, "save_json", side_effect=lambda k, d, compact=None: saved.append((k, d, compact))):
            data, meta = factors.load_factors(force_refresh=False)
        self.assertEqual(data["dates"], ["1999-01-04", "2026-12-18"])
        self.assertEqual(len(saved), 1)
        self.assertTrue(saved[0][2])
        self.assertEqual(meta["source"], "cache")

        # Verify storage.save_json defaults to compact JSON when GCS_BUCKET is active
        fake_blob = MagicMock()
        fake_bucket = MagicMock()
        fake_bucket.blob.return_value = fake_blob
        storage.clear_cache()
        with patch.object(storage, "_GCS_BUCKET", "test-bucket"), \
             patch.object(storage, "_bucket", return_value=fake_bucket):
            storage.save_json("compact_test", {"a": 1, "b": [2, 3]})
        uploaded_text = fake_blob.upload_from_string.call_args.args[0]
        self.assertEqual(uploaded_text, '{"a":1,"b":[2,3]}')

    def test_p123_timeout_504_rerun_timeout_and_async_backtest_polling(self):
        # 1. ReadTimeout maps cleanly to HTTP 504 with timeout detail (distinct from 502 connection error)
        with patch.object(main._P123_HTTP, "request", side_effect=requests.ReadTimeout("slow")), \
             patch.object(main, "_bearer_token", return_value="tok"):
            with self.assertRaises(HTTPException) as ctx:
                main.p123_post("/strategy/1/rerun", {}, timeout=(15, 900))
            self.assertEqual(ctx.exception.status_code, 504)
            self.assertIn("900s", str(ctx.exception.detail))

        # 2. _run_rerun passes (connect, P123_RERUN_TIMEOUT) to /rerun
        seen_timeouts = []

        def fake_post(ep, payload, timeout=(15, 120)):
            seen_timeouts.append((ep, timeout))
            return {}

        req = main.BacktestRequest(strategyId=10, startDate="2005-01-01", endDate="2025-12-31")
        with patch.object(main, "p123_post", side_effect=fake_post), \
             patch.object(main, "p123_get", return_value={"dailyPerf": {}, "stats": {}, "summary": {}}):
            main._run_rerun(99, {"rebalance": {"sizingMethod": "DYNAMIC"}}, req, "DYNAMIC")
        self.assertEqual(seen_timeouts, [("/strategy/99/rerun", (main.P123_CONNECT_TIMEOUT, main.P123_RERUN_TIMEOUT))])
        self.assertGreaterEqual(main.P123_RERUN_TIMEOUT, 900)

        # 3. Async /api/backtest/start -> poll /api/backtest/status/{job_id} -> done
        main._BACKTEST_JOBS.clear()
        main._BACKTEST_ACTIVE_ID = None
        gate = threading.Event()

        def fake_exec(r, target_ts=None, lightweight=False):
            gate.wait(timeout=5)
            return {"equityCurve": [], "annualReturns": [], "metrics": {"cagr": 12.3}, "quota": main.QUOTA_STATE}

        with patch.object(main, "_load_strategies_list", return_value=[{"id": 10, "name": "S"}]), \
             patch.object(main, "_load_settings", return_value={"shadowSimId": 99, "shadowSimIdStatic": None}), \
             patch.object(main, "_execute_shadow_backtest", side_effect=fake_exec):
            started = main.start_backtest(req)
            jid = started["jobId"]
            self.assertEqual(started["state"], "running")

            # Concurrent second start while running returns 409
            with self.assertRaises(HTTPException) as c409:
                main.start_backtest(req)
            self.assertEqual(c409.exception.status_code, 409)

            running = main.backtest_status(jid)
            self.assertEqual(running["state"], "running")
            self.assertIsInstance(running["elapsedSec"], float)

            gate.set()
            final = None
            for _ in range(50):
                final = main.backtest_status(jid)
                if final["state"] != "running":
                    break
                time.sleep(0.02)
            self.assertIsNotNone(final)
            self.assertEqual(final["state"], "done")
            self.assertEqual(final["result"]["metrics"]["cagr"], 12.3)

        # Invalid job id returns 400
        with self.assertRaises(HTTPException) as c400:
            main.backtest_status("../bad")
        self.assertEqual(c400.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
