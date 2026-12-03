# SPDX-License-Identifier: MIT
"""Thread-safe HTTP/1.1 keep-alive connection pool (standard library only).

Reuses TCP + TLS connections across calls to the same origin instead of
paying a fresh handshake on every tool call. Does not follow redirects
automatically, so credentials are never forwarded to redirect targets.
"""

from __future__ import annotations

import http.client
import io
import select
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

_SAFE_RETRY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _socket_closed(conn: http.client.HTTPConnection) -> bool:
    sock = conn.sock
    if sock is None:
        return True
    try:
        readable, _, _ = select.select([sock], [], [], 0.0)
        return bool(readable)
    except (OSError, ValueError):
        return True


class PooledResponse:
    """Wraps an ``http.client.HTTPResponse`` and returns its connection to
    the pool once the response body has been completely read."""

    def __init__(
        self,
        pool: "HttpConnectionPool",
        key: Tuple[str, str, int],
        conn: http.client.HTTPConnection,
        resp: http.client.HTTPResponse,
    ) -> None:
        self._pool = pool
        self._key = key
        self._conn: Optional[http.client.HTTPConnection] = conn
        self._resp = resp
        self.status = resp.status
        self.code = resp.status
        self.reason = resp.reason
        self.headers = resp.headers
        self._eof = False

    def read(self, amt: Optional[int] = None) -> bytes:
        data = self._resp.read(amt) if amt is not None else self._resp.read()
        if amt is None or not data or self._resp.isclosed():
            self._eof = True
        return data

    def readline(self, limit: int = -1) -> bytes:
        line = self._resp.readline(limit)
        if not line or self._resp.isclosed():
            self._eof = True
        return line

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        reusable = False
        try:
            if not self._eof and self._resp.length == 0:
                self._eof = True
            conn_hdr = (self.headers.get("Connection") or "").lower()
            if self._eof and self._resp.version == 11 and "close" not in conn_hdr:
                reusable = True
            self._resp.close()
        except Exception:
            reusable = False
        if reusable:
            self._pool._put(self._key, conn)
        else:
            try:
                conn.close()
            except Exception:
                pass

    def __enter__(self) -> "PooledResponse":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class HttpConnectionPool:
    """Per-origin HTTP/1.1 keep-alive connection pool."""

    def __init__(self, max_idle_per_origin: int = 8, idle_ttl_s: float = 45.0) -> None:
        self._max_idle = max(1, int(max_idle_per_origin))
        self._idle_ttl = float(idle_ttl_s)
        self._lock = threading.Lock()
        self._idle: Dict[Tuple[str, str, int], List[Tuple[http.client.HTTPConnection, float]]] = {}
        self._ssl_ctx: Any = None
        self._closed = False

    def _ssl(self) -> Any:
        if self._ssl_ctx is None:
            import ssl

            self._ssl_ctx = ssl.create_default_context()
        return self._ssl_ctx

    @staticmethod
    def should_bypass(scheme: str) -> bool:
        """Fall back to urllib when an environment proxy is set for this scheme."""
        proxies = urllib.request.getproxies()
        return bool(proxies.get(scheme) or proxies.get("all"))

    def _get(self, key: Tuple[str, str, int], timeout: float, check_alive: bool = False) -> Tuple[http.client.HTTPConnection, bool]:
        scheme, host, port = key
        now = time.monotonic()
        stale: List[http.client.HTTPConnection] = []
        chosen: Optional[http.client.HTTPConnection] = None
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                conn, returned_at = bucket.pop()
                if now - returned_at > self._idle_ttl or self._closed or (check_alive and _socket_closed(conn)):
                    stale.append(conn)
                    continue
                chosen = conn
                break
        for conn in stale:
            try:
                conn.close()
            except Exception:
                pass
        if chosen is not None:
            chosen.timeout = max(0.1, timeout)
            if chosen.sock is not None:
                chosen.sock.settimeout(chosen.timeout)
            return chosen, True
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=max(0.1, timeout), context=self._ssl()), False
        return http.client.HTTPConnection(host, port, timeout=max(0.1, timeout)), False

    def _put(self, key: Tuple[str, str, int], conn: http.client.HTTPConnection) -> None:
        drop: Optional[http.client.HTTPConnection] = None
        with self._lock:
            if self._closed:
                drop = conn
            else:
                bucket = self._idle.setdefault(key, [])
                if len(bucket) >= self._max_idle:
                    drop = bucket.pop(0)[0]
                bucket.append((conn, time.monotonic()))
        if drop is not None:
            try:
                drop.close()
            except Exception:
                pass

    def open(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes],
        timeout: float,
        error_threshold: int = 400,
        error_read_bytes: int = 8192,
    ) -> PooledResponse:
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        host = parts.hostname or ""
        port = parts.port or (443 if scheme == "https" else 80)
        target = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
        key = (scheme, host, port)
        req_headers = dict(headers)
        req_headers.setdefault("Connection", "keep-alive")

        safe_retry = method.upper() in _SAFE_RETRY_METHODS
        for attempt in (1, 2):
            conn, reused = self._get(key, timeout, check_alive=not safe_retry)
            try:
                conn.request(method, target, body=body, headers=req_headers)
                resp = conn.getresponse()
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError, http.client.BadStatusLine) as exc:
                try:
                    conn.close()
                except Exception:
                    pass
                if reused and attempt == 1 and safe_retry:
                    continue
                raise urllib.error.URLError(exc)
            except ValueError:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
            except (OSError, http.client.HTTPException) as exc:
                try:
                    conn.close()
                except Exception:
                    pass
                raise urllib.error.URLError(exc)

            pooled = PooledResponse(self, key, conn, resp)
            if error_threshold and resp.status >= error_threshold:
                try:
                    err_body = pooled.read(error_read_bytes + 1)
                except Exception:
                    err_body = b""
                finally:
                    pooled.close()
                raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.headers, io.BytesIO(err_body))
            return pooled
        raise urllib.error.URLError("connection failed")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for conn, _ in bucket:
                try:
                    conn.close()
                except Exception:
                    pass
