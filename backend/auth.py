"""
backend/auth.py — Mandatory fail-closed IAP JWT verification for Cloud Run.

In cloud deployments (GCS_BUCKET or K_SERVICE set), every /api/* request MUST
carry a valid Google-signed X-Goog-IAP-JWT-Assertion whose:
  - ES256 signature verifies against Google's IAP JWK certs (TTL-cached with
    automatic single refresh on key rotation),
  - `aud` matches the pinned IAP_AUDIENCE,
  - `iss` == "https://cloud.google.com/iap",
  - `email` is present in ALLOWED_EMAILS.

If IAP_AUDIENCE or ALLOWED_EMAILS is unset in cloud mode, the gate fails closed
with HTTP 503. Local dev (no GCS_BUCKET / K_SERVICE) bypasses IAP verification.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import threading
from time import monotonic
from typing import Any

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException

log = logging.getLogger("p123-strategy-lab.auth")

_IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
_IAP_ISSUER = "https://cloud.google.com/iap"

_certs_lock = threading.Lock()
_certs_cache: dict[str, bytes] = {}
_certs_expires_at: float = 0.0
_http = requests.Session()


def is_cloud_mode() -> bool:
    return bool(os.environ.get("GCS_BUCKET", "").strip() or os.environ.get("K_SERVICE", "").strip())


def get_iap_audience() -> str | None:
    return os.environ.get("IAP_AUDIENCE", "").strip() or None


def get_allowed_emails() -> frozenset[str]:
    return frozenset(
        e.strip().lower()
        for e in os.environ.get("ALLOWED_EMAILS", "").split(",")
        if e.strip()
    )


def _b64url_decode(val: str) -> bytes:
    pad = "=" * ((4 - len(val) % 4) % 4)
    return base64.urlsafe_b64decode(val + pad)


def _jwk_to_pem(jwk: dict[str, Any]) -> bytes | None:
    if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        return None
    x = int.from_bytes(_b64url_decode(jwk["x"]), "big")
    y = int.from_bytes(_b64url_decode(jwk["y"]), "big")
    pub = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    return pub.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def _parse_certs_payload(payload: dict[str, Any]) -> dict[str, bytes]:
    certs: dict[str, bytes] = {}
    if isinstance(payload.get("keys"), list):
        for jwk in payload["keys"]:
            kid = jwk.get("kid")
            if not kid:
                continue
            pem = _jwk_to_pem(jwk)
            if pem:
                certs[str(kid)] = pem
    else:
        for kid, pem in payload.items():
            if isinstance(pem, str) and "BEGIN" in pem:
                certs[str(kid)] = pem.encode("utf-8")
    return certs


def _parse_cache_ttl(cache_control: str | None) -> float:
    if cache_control:
        m = re.search(r"max-age=(\d+)", cache_control)
        if m:
            return float(max(60, min(3600, int(m.group(1)))))
    return 3600.0


def _get_iap_certs(force_refresh: bool = False) -> dict[str, bytes]:
    global _certs_cache, _certs_expires_at
    now = monotonic()
    if not force_refresh and _certs_cache and now < _certs_expires_at:
        return _certs_cache

    with _certs_lock:
        now = monotonic()
        if not force_refresh and _certs_cache and now < _certs_expires_at:
            return _certs_cache
        resp = _http.get(_IAP_CERTS_URL, timeout=10)
        resp.raise_for_status()
        certs = _parse_certs_payload(resp.json())
        if not certs:
            raise ValueError("IAP certs endpoint returned no usable ES256 keys.")
        ttl = _parse_cache_ttl(resp.headers.get("Cache-Control"))
        _certs_cache = certs
        _certs_expires_at = monotonic() + ttl
        return _certs_cache


def verify_iap_jwt(iap_assertion: str | None) -> str:
    """Verify X-Goog-IAP-JWT-Assertion in cloud mode; returns verified email."""
    from google.auth import exceptions as _gexc
    from google.auth import jwt as _gjwt

    audience = get_iap_audience()
    allowed = get_allowed_emails()
    if not audience or not allowed:
        log.error("Cloud auth misconfigured: IAP_AUDIENCE or ALLOWED_EMAILS is unset.")
        raise HTTPException(
            status_code=503,
            detail="Cloud authentication is not configured (IAP_AUDIENCE / ALLOWED_EMAILS missing).",
        )
    if not iap_assertion:
        raise HTTPException(status_code=401, detail="Missing IAP authentication assertion.")

    claims = None
    last_err: Exception | None = None
    for force_refresh in (False, True):
        try:
            certs = _get_iap_certs(force_refresh=force_refresh)
            claims = _gjwt.decode(
                iap_assertion,
                certs=certs,
                audience=audience,
                verify=True,
                clock_skew_in_seconds=10,
            )
            break
        except _gexc.MalformedError as e:
            last_err = e
            if not force_refresh:
                continue
        except Exception as e:
            last_err = e
            break

    if claims is None:
        log.warning("IAP assertion verification failed: %s", last_err)
        raise HTTPException(status_code=401, detail="Invalid IAP authentication assertion.")

    if claims.get("iss") != _IAP_ISSUER:
        log.warning("IAP assertion rejected: unexpected issuer %r", claims.get("iss"))
        raise HTTPException(status_code=401, detail="Invalid IAP authentication issuer.")

    email = (claims.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="IAP assertion missing email claim.")
    if email not in allowed:
        log.warning("Rejected caller not in ALLOWED_EMAILS: %s", email)
        raise HTTPException(status_code=403, detail="Your account is not authorized for this app.")

    return email
