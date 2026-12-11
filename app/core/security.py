from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Dict, Optional, Tuple


class NonceCache:
    """In-memory bounded replay-protection cache with automatic expiry cleanup."""

    def __init__(self, ttl_seconds: int = 300, max_entries: int = 10000) -> None:
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._store: Dict[str, float] = {}
        self._lock = threading.Lock()

    def check_and_record(self, key: str, now: Optional[float] = None) -> bool:
        """Return True if nonce is fresh and recorded; False if replayed."""
        ts = now if now is not None else time.time()
        with self._lock:
            if len(self._store) >= self._max_entries:
                self._prune_locked(ts)
            expiry = self._store.get(key)
            if expiry is not None and expiry > ts:
                return False
            self._store[key] = ts + self._ttl
            return True

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, exp in self._store.items() if exp <= now]
        for k in expired:
            del self._store[k]
        if len(self._store) >= self._max_entries:
            # Drop oldest entries if still full
            oldest = sorted(self._store.items(), key=lambda item: item[1])[: len(self._store) // 2]
            for k, _ in oldest:
                del self._store[k]


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_signature(
    secret_token: str,
    client_id: str,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> str:
    """
    Canonical HMAC-SHA256 signature shared by ERP and local gateway:
    signing_string = "{METHOD}\n{PATH}\n{CLIENT_ID}\n{TIMESTAMP}\n{NONCE}\n{SHA256(BODY)}"
    """
    body_hash = sha256_hex(body)
    canonical = "\n".join(
        [
            method.upper(),
            path,
            client_id,
            str(timestamp),
            nonce,
            body_hash,
        ]
    )
    return hmac.new(
        secret_token.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def build_signed_headers(
    client_id: str,
    secret_token: str,
    method: str,
    path: str,
    body: bytes = b"",
    timestamp: Optional[int] = None,
    nonce: Optional[str] = None,
) -> Dict[str, str]:
    ts_str = str(int(timestamp if timestamp is not None else time.time()))
    nonce_val = nonce or secrets.token_hex(16)
    sig = compute_signature(
        secret_token=secret_token,
        client_id=client_id,
        method=method,
        path=path,
        timestamp=ts_str,
        nonce=nonce_val,
        body=body,
    )
    return {
        "X-Client-Id": client_id,
        "X-Timestamp": ts_str,
        "X-Nonce": nonce_val,
        "X-Signature": sig,
    }


class RequestSignerVerifier:
    def __init__(self, ttl_seconds: int = 300) -> None:
        self._ttl = ttl_seconds
        self._nonce_cache = NonceCache(ttl_seconds=ttl_seconds)

    def verify(
        self,
        expected_client_id: str,
        secret_token: str,
        headers: Dict[str, str],
        method: str,
        path: str,
        body: bytes,
        ttl_seconds: Optional[int] = None,
    ) -> Tuple[bool, str]:
        normalized = {k.lower(): v for k, v in headers.items()}
        client_id = normalized.get("x-client-id", "").strip()
        ts_raw = normalized.get("x-timestamp", "").strip()
        nonce = normalized.get("x-nonce", "").strip()
        signature = normalized.get("x-signature", "").strip()

        if not all([client_id, ts_raw, nonce, signature]):
            return False, "Missing required authentication headers"

        if not hmac.compare_digest(client_id, expected_client_id):
            return False, "Invalid X-Client-Id"

        try:
            ts_int = int(ts_raw)
        except ValueError:
            return False, "Invalid X-Timestamp format"

        now = time.time()
        window = ttl_seconds if ttl_seconds is not None else self._ttl
        if abs(now - ts_int) > window:
            return False, "Request timestamp expired"

        expected_sig = compute_signature(
            secret_token=secret_token,
            client_id=client_id,
            method=method,
            path=path,
            timestamp=ts_raw,
            nonce=nonce,
            body=body,
        )
        if not hmac.compare_digest(signature.lower(), expected_sig.lower()):
            return False, "Invalid X-Signature"

        replay_key = f"{client_id}:{ts_raw}:{nonce}"
        if not self._nonce_cache.check_and_record(replay_key, now=now):
            return False, "Duplicate request nonce (replay detected)"

        return True, "ok"


request_verifier = RequestSignerVerifier()
