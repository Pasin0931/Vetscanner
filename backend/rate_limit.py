from collections import deque
import math
import os
import threading
import time
from typing import Callable, Deque, Dict, Optional, Tuple

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware


def get_client_ip(request: Request) -> str:
    """Extract the real client IP, respecting Cloudflare and reverse-proxy headers."""
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip and cf_ip.strip():
        return cf_ip.strip()

    xff = request.headers.get("x-forwarded-for")
    if xff:
        first_ip = xff.split(",")[0].strip()
        if first_ip:
            return first_ip

    real_ip = request.headers.get("x-real-ip")
    if real_ip and real_ip.strip():
        return real_ip.strip()

    if request.client and request.client.host:
        return request.client.host

    return "unknown"


def get_rate_limit_bucket(path: str) -> str:
    """Classify request paths into rate-limit tiers."""
    if path.startswith(("/auth/login", "/auth/register", "/auth/google/login")):
        return "auth"
    if path.startswith("/scan/upload/") or (path.startswith("/scan/") and path.endswith("/status")):
        return "upload"
    return "default"


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter keyed by (ip, bucket)."""

    def __init__(
        self,
        window_seconds: int = 60,
        default_limit: int = 60,
        auth_limit: int = 15,
        upload_limit: int = 300,
        time_func: Callable[[], float] = time.time,
        cleanup_interval: int = 300,
    ):
        self.window_seconds = window_seconds
        self.limits: Dict[str, int] = {
            "default": default_limit,
            "auth": auth_limit,
            "upload": upload_limit,
        }
        self._time = time_func
        self._cleanup_interval = cleanup_interval
        self._last_cleanup = self._time()
        self._requests: Dict[Tuple[str, str], Deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, client_ip: str, bucket: str = "default") -> Tuple[bool, int, int, int, int]:
        """
        Record a request if allowed.

        Returns:
            (allowed, limit, remaining, reset_epoch, retry_after_seconds)
        """
        now = self._time()
        limit = self.limits.get(bucket, self.limits["default"])
        window_start = now - self.window_seconds
        key = (client_ip, bucket)

        with self._lock:
            self._maybe_cleanup(now)

            timestamps = self._requests.get(key)
            if timestamps is None:
                timestamps = deque()
                self._requests[key] = timestamps

            while timestamps and timestamps[0] <= window_start:
                timestamps.popleft()

            if len(timestamps) >= limit:
                oldest = timestamps[0]
                retry_after = max(1, int(math.ceil(oldest + self.window_seconds - now)))
                reset_epoch = int(math.ceil(oldest + self.window_seconds))
                return False, limit, 0, reset_epoch, retry_after

            timestamps.append(now)
            remaining = max(0, limit - len(timestamps))
            reset_epoch = int(math.ceil(timestamps[0] + self.window_seconds))
            return True, limit, remaining, reset_epoch, 0

    def _maybe_cleanup(self, now: float) -> None:
        if now - self._last_cleanup < self._cleanup_interval:
            return
        self._last_cleanup = now
        window_start = now - self.window_seconds
        stale_keys = [
            key
            for key, timestamps in self._requests.items()
            if not timestamps or timestamps[-1] <= window_start
        ]
        for key in stale_keys:
            del self._requests[key]

    def reset(self) -> None:
        """Clear all recorded request timestamps (useful for tests)."""
        with self._lock:
            self._requests.clear()
            self._last_cleanup = self._time()


def create_rate_limiter_from_env() -> SlidingWindowRateLimiter:
    return SlidingWindowRateLimiter(
        window_seconds=int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60")),
        default_limit=int(os.getenv("RATE_LIMIT_REQUESTS", "60")),
        auth_limit=int(os.getenv("RATE_LIMIT_AUTH_REQUESTS", "15")),
        upload_limit=int(os.getenv("RATE_LIMIT_UPLOAD_REQUESTS", "300")),
    )


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, limiter: Optional[SlidingWindowRateLimiter] = None, enabled: Optional[bool] = None):
        super().__init__(app)
        self.limiter = limiter or create_rate_limiter_from_env()
        if enabled is None:
            self.enabled = os.getenv("RATE_LIMIT_ENABLED", "true").lower() == "true"
        else:
            self.enabled = enabled

    async def dispatch(self, request: Request, call_next):
        if not self.enabled or request.method == "OPTIONS":
            return await call_next(request)

        client_ip = get_client_ip(request)
        bucket = get_rate_limit_bucket(request.url.path)
        allowed, limit, remaining, reset_epoch, retry_after = self.limiter.check(client_ip, bucket)

        headers = {
            "X-RateLimit-Limit": str(limit),
            "X-RateLimit-Remaining": str(remaining),
            "X-RateLimit-Reset": str(reset_epoch),
        }

        if not allowed:
            headers["Retry-After"] = str(retry_after)
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many requests. Please try again later."},
                headers=headers,
            )

        response = await call_next(request)
        for header_name, header_value in headers.items():
            response.headers[header_name] = header_value
        return response
