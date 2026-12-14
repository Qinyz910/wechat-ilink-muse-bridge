"""Thread-local HTTP/HTTPS Keep-Alive transport using Python stdlib only.

Reuses TLS sessions across consecutive iLink API calls (e.g. daemon poller
loops and single-process hook-tick sequences: poll -> getconfig -> sendtyping)
without introducing third-party dependencies.

Production guarantees:
  * Honors standard `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY` environment
    variables (including Basic proxy authentication and `CONNECT` tunneling)
    while preserving Keep-Alive reuse.
  * Recovers cleanly from idle keep-alive disconnects (including TLS
    `ssl.SSLEOFError` / `RemoteDisconnected` / `BrokenPipeError`) ONLY when
    `reused=True` and `allow_stale_retry=True` (explicitly disabled for
    `sendmessage`, whose retry policy with a pinned `client_id` belongs
    exclusively to `sender.py`).
  * Tracks active connections so graceful shutdown (`abort_all_connections()`)
    can immediately unblock a waiting 35s long-poll socket without waiting for
    socket timeout.
"""
from __future__ import annotations

import base64
import contextlib
import http.client
import io
import json
import random
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import unquote, urlsplit

from .config import cfg

MAX_IDLE_SECS = 25.0
_MAX_POOLED_PER_THREAD = 8

_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    EOFError,
    ssl.SSLEOFError,
    ssl.SSLError,
)


class _PooledConn:
    __slots__ = ("conn", "last_used")

    def __init__(self, conn: http.client.HTTPConnection, now: float):
        self.conn = conn
        self.last_used = now


def _resolve_proxy(scheme: str, host: str) -> tuple[str | None, int | None, str | None, str | None]:
    """Resolve HTTP(S) proxy for `(scheme, host)` honoring `NO_PROXY`.

    Returns `(proxy_scheme, proxy_port, proxy_host, proxy_auth_header)` or
    `(None, None, None, None)` when connecting directly.
    """
    if host in ("localhost", "127.0.0.1", "::1"):
        return None, None, None, None
    try:
        if urllib.request.proxy_bypass(host):
            return None, None, None, None
    except Exception:
        pass
    proxies = urllib.request.getproxies()
    raw_proxy = proxies.get(scheme) or proxies.get("all")
    if not raw_proxy:
        return None, None, None, None
    if "://" not in raw_proxy:
        raw_proxy = f"http://{raw_proxy}"
    p = urlsplit(raw_proxy)
    if p.scheme not in ("http", "https") or not p.hostname:
        return None, None, None, None
    p_port = p.port or (443 if p.scheme == "https" else 80)
    auth_hdr = None
    if p.username is not None:
        creds = f"{unquote(p.username)}:{unquote(p.password or '')}".encode("utf-8")
        auth_hdr = "Basic " + base64.b64encode(creds).decode("ascii")
    return p.scheme, p_port, p.hostname, auth_hdr


class KeepAlivePool:
    """Thread-local keep-alive connection pool keyed by (scheme, host, port, proxy)."""

    def __init__(self, max_idle_secs: float = MAX_IDLE_SECS):
        self._local = threading.local()
        self._max_idle_secs = max_idle_secs
        self._ssl_ctx = ssl.create_default_context()
        self._lock = threading.Lock()
        self._active: dict[int, set[http.client.HTTPConnection]] = {}
        self._all_pools: list[dict[tuple, _PooledConn]] = []

    def _pool(self) -> dict[tuple, _PooledConn]:
        pool = getattr(self._local, "conns", None)
        if pool is None:
            pool = {}
            self._local.conns = pool
            with self._lock:
                self._all_pools.append(pool)
        return pool

    def _make_conn(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout: float,
        proxy: tuple[str | None, int | None, str | None, str | None],
    ) -> http.client.HTTPConnection:
        p_scheme, p_port, p_host, p_auth = proxy
        if p_host is not None and p_port is not None:
            if scheme == "https":
                conn = http.client.HTTPSConnection(
                    p_host, p_port, timeout=timeout, context=self._ssl_ctx
                )
                tunnel_hdrs = {"Proxy-Authorization": p_auth} if p_auth else None
                conn.set_tunnel(host, port, headers=tunnel_hdrs)
                return conn
            if p_scheme == "https":
                return http.client.HTTPSConnection(
                    p_host, p_port, timeout=timeout, context=self._ssl_ctx
                )
            return http.client.HTTPConnection(p_host, p_port, timeout=timeout)

        if scheme == "https":
            return http.client.HTTPSConnection(
                host, port, timeout=timeout, context=self._ssl_ctx
            )
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _evict_expired(self, pool: dict[tuple, _PooledConn], now: float) -> None:
        stale_keys = [
            k for k, v in pool.items()
            if v.conn.sock is None or (now - v.last_used) > self._max_idle_secs
        ]
        for k in stale_keys:
            entry = pool.pop(k, None)
            if entry is not None:
                with contextlib.suppress(Exception):
                    entry.conn.close()
        while len(pool) > _MAX_POOLED_PER_THREAD:
            oldest_key = min(pool, key=lambda k: pool[k].last_used)
            entry = pool.pop(oldest_key, None)
            if entry is not None:
                with contextlib.suppress(Exception):
                    entry.conn.close()

    def _acquire(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout: float,
        proxy: tuple[str | None, int | None, str | None, str | None],
    ) -> tuple[http.client.HTTPConnection, bool]:
        pool = self._pool()
        now = time.monotonic()
        self._evict_expired(pool, now)
        key = (scheme, host, port, proxy[2], proxy[1])
        entry = pool.pop(key, None)
        if entry is not None:
            if (
                entry.conn.sock is not None
                and (now - entry.last_used) <= self._max_idle_secs
            ):
                entry.conn.timeout = timeout
                with contextlib.suppress(OSError):
                    entry.conn.sock.settimeout(timeout)
                return entry.conn, True
            with contextlib.suppress(Exception):
                entry.conn.close()
        return self._make_conn(scheme, host, port, timeout, proxy), False

    def _release(
        self,
        key: tuple,
        conn: http.client.HTTPConnection,
    ) -> None:
        if conn.sock is None:
            return
        pool = self._pool()
        old = pool.pop(key, None)
        if old is not None:
            with contextlib.suppress(Exception):
                old.conn.close()
        pool[key] = _PooledConn(conn, time.monotonic())
        self._evict_expired(pool, time.monotonic())

    def close_thread_connections(self) -> None:
        """Close all cached connections owned by the calling thread."""
        pool = getattr(self._local, "conns", None)
        if not pool:
            return
        for entry in list(pool.values()):
            with contextlib.suppress(Exception):
                entry.conn.close()
        pool.clear()

    def abort_thread_connections(self, thread_ident: int) -> None:
        """Force-shutdown active sockets belonging ONLY to `thread_ident`."""
        with self._lock:
            active = list(self._active.get(thread_ident, ()))
        for conn in active:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(Exception):
                conn.close()

    def abort_all_connections(self) -> None:
        """Force-shutdown all in-flight and idle sockets (for instant graceful SIGTERM)."""
        with self._lock:
            active = [c for conns in self._active.values() for c in conns]
            pools = list(self._all_pools)
        for conn in active:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(Exception):
                conn.close()
        for pool in pools:
            for key in list(pool.keys()):
                entry = pool.pop(key, None)
                if entry is not None:
                    with contextlib.suppress(Exception):
                        entry.conn.close()

    def request_json(
        self,
        method: str,
        url: str,
        body: dict | None = None,
        req_headers: dict[str, str] | None = None,
        timeout: float = 40,
        allow_stale_retry: bool = True,
    ) -> dict:
        parts = urlsplit(url)
        scheme = parts.scheme or "https"
        host = parts.hostname or ""
        port = parts.port or (443 if scheme == "https" else 80)
        proxy = _resolve_proxy(scheme, host)
        key = (scheme, host, port, proxy[2], proxy[1])

        if proxy[2] is not None and scheme == "http":
            # Plain HTTP over proxy uses absolute-form request target.
            target = url
        else:
            target = parts.path or "/"
            if parts.query:
                target = f"{target}?{parts.query}"

        payload = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = dict(req_headers or {})
        hdrs.setdefault("Connection", "keep-alive")
        if proxy[2] is not None and scheme == "http" and proxy[3]:
            hdrs.setdefault("Proxy-Authorization", proxy[3])
        if payload is not None:
            hdrs["Content-Length"] = str(len(payload))

        tid = threading.get_ident()
        for attempt in range(2):
            conn, reused = self._acquire(scheme, host, port, timeout, proxy)
            with self._lock:
                self._active.setdefault(tid, set()).add(conn)
            try:
                conn.request(method, target, body=payload, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read()
                status = resp.status
                reason = resp.reason
                will_close = resp.will_close
                resp_headers = resp.headers
            except _STALE_CONN_ERRORS:
                with contextlib.suppress(Exception):
                    conn.close()
                if reused and allow_stale_retry and attempt == 0:
                    continue
                raise
            except Exception:
                with contextlib.suppress(Exception):
                    conn.close()
                raise
            finally:
                with self._lock:
                    bucket = self._active.get(tid)
                    if bucket is not None:
                        bucket.discard(conn)
                        if not bucket:
                            self._active.pop(tid, None)

            if will_close:
                with contextlib.suppress(Exception):
                    conn.close()
            else:
                self._release(key, conn)

            if status >= 400:
                raise urllib.error.HTTPError(
                    url, status, reason, resp_headers, io.BytesIO(raw)
                )
            return json.loads(raw.decode("utf-8"))

        raise RuntimeError("unreachable")


_DEFAULT_POOL = KeepAlivePool()


def close_connections() -> None:
    """Close pooled HTTP connections for the current thread."""
    _DEFAULT_POOL.close_thread_connections()


def abort_thread_connections(thread_ident: int | None) -> None:
    """Interrupt active HTTP sockets owned by a specific thread (e.g., Poller on SIGTERM)."""
    if thread_ident is not None:
        _DEFAULT_POOL.abort_thread_connections(thread_ident)


def abort_all_connections() -> None:
    """Interrupt all active and idle HTTP sockets across threads (shutdown helper)."""
    _DEFAULT_POOL.abort_all_connections()


def headers(token: str | None = None) -> dict[str, str]:
    uin = str(random.randint(0, 0xFFFFFFFF))
    h = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": base64.b64encode(uin.encode("ascii")).decode("ascii"),
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def api(
    method: str,
    path: str,
    body: dict | None = None,
    token: str | None = None,
    timeout: float = 40,
) -> dict:
    """Call an iLink JSON endpoint using the thread-local Keep-Alive pool."""
    url = f"{cfg('BASE_URL')}/{path}"
    # Never auto-retry sendmessage on an ambiguous connection drop; sender.py
    # owns retry semantics with a pinned client_id.
    allow_stale_retry = not path.endswith("sendmessage")
    return _DEFAULT_POOL.request_json(
        method,
        url,
        body=body,
        req_headers=headers(token),
        timeout=timeout,
        allow_stale_retry=allow_stale_retry,
    )
