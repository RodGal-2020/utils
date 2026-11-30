"""HTTP layer: per-host rate limiting, retries with backoff and an on-disk cache."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

USER_AGENT = "imgpicker/2.0 (teaching use; local tool; contact: local user)"
MAX_RETRIES = 5


class RateLimiter:
    """Minimum interval between requests to the same host, shared by all threads."""

    def __init__(self, default_interval: float = 0.2, per_host: dict | None = None):
        self.default = default_interval
        self.per_host = per_host or {}
        self._next: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, host: str) -> None:
        interval = self.per_host.get(host, self.default)
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next.get(host, 0.0))
            self._next[host] = slot + interval
        if slot > now:
            time.sleep(slot - now)

    def penalize(self, host: str, seconds: float) -> None:
        """After a 429, push back every request to this host."""
        with self._lock:
            self._next[host] = max(self._next.get(host, 0.0), time.monotonic() + seconds)


class Cache:
    """Tiny SQLite key/value cache (thread-safe), with expiry."""

    def __init__(self, path: Path, ttl_days: float = 14):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT, ts REAL)")
        self._lock = threading.Lock()
        self.ttl = ttl_days * 86400

    def get(self, key: str):
        with self._lock:
            row = self._db.execute("SELECT v, ts FROM kv WHERE k = ?", (key,)).fetchone()
        if row and time.time() - row[1] < self.ttl:
            return json.loads(row[0])
        return None

    def set(self, key: str, value) -> None:
        with self._lock:
            self._db.execute("REPLACE INTO kv VALUES (?, ?, ?)",
                             (key, json.dumps(value), time.time()))
            self._db.commit()


class Http:
    def __init__(self, cache: Cache | None = None, limiter: RateLimiter | None = None):
        self.cache = cache
        self.limiter = limiter or RateLimiter(per_host={
            "commons.wikimedia.org": 0.25, "www.wikidata.org": 0.25,
            "upload.wikimedia.org": 0.25, "api.openverse.org": 0.5, "pixabay.com": 0.2,
        })

    def get(self, url: str, params: dict | None = None) -> bytes:
        """GET with rate limiting and retries on 429/5xx."""
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        host = urllib.parse.urlsplit(url).hostname or ""
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        for attempt in range(MAX_RETRIES + 1):
            self.limiter.wait(host)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return resp.read()
            except urllib.error.HTTPError as e:
                if e.code not in (429, 500, 502, 503, 504) or attempt == MAX_RETRIES:
                    raise
                retry_after = e.headers.get("Retry-After", "")
                wait = int(retry_after) if retry_after.isdigit() else 2 * 2 ** attempt
                self.limiter.penalize(host, wait)
            except urllib.error.URLError:
                if attempt == MAX_RETRIES:
                    raise
                time.sleep(1 + attempt)
        raise RuntimeError("unreachable")

    def json(self, url: str, params: dict | None = None, cache: bool = True):
        key = url + "?" + urllib.parse.urlencode(sorted((params or {}).items()))
        if cache and self.cache and (hit := self.cache.get(key)) is not None:
            return hit
        data = json.loads(self.get(url, params))
        if cache and self.cache:
            self.cache.set(key, data)
        return data
