import sys
from pathlib import Path
import unittest

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rate_limit import (
    RateLimitMiddleware,
    SlidingWindowRateLimiter,
    get_rate_limit_bucket,
)


class FakeClock:
    def __init__(self, initial: float = 1000.0):
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestRateLimiterUnit(unittest.TestCase):
    def test_bucket_classification(self):
        self.assertEqual(get_rate_limit_bucket("/auth/login"), "auth")
        self.assertEqual(get_rate_limit_bucket("/auth/register"), "auth")
        self.assertEqual(get_rate_limit_bucket("/auth/google/login"), "auth")
        self.assertEqual(get_rate_limit_bucket("/auth/me"), "default")
        self.assertEqual(get_rate_limit_bucket("/patients"), "default")
        self.assertEqual(get_rate_limit_bucket("/scan/upload/abc/chunk"), "upload")
        self.assertEqual(get_rate_limit_bucket("/scan/abc123/status"), "upload")

    def test_sliding_window_blocks_and_recovers(self):
        clock = FakeClock(1000.0)
        limiter = SlidingWindowRateLimiter(
            window_seconds=60,
            default_limit=3,
            auth_limit=2,
            upload_limit=5,
            time_func=clock,
        )

        # First 3 requests allowed
        for expected_remaining in (2, 1, 0):
            allowed, limit, remaining, reset_epoch, retry_after = limiter.check("1.2.3.4", "default")
            self.assertTrue(allowed)
            self.assertEqual(limit, 3)
            self.assertEqual(remaining, expected_remaining)
            self.assertEqual(retry_after, 0)
            self.assertEqual(reset_epoch, 1060)

        # 4th request blocked
        allowed, limit, remaining, reset_epoch, retry_after = limiter.check("1.2.3.4", "default")
        self.assertFalse(allowed)
        self.assertEqual(limit, 3)
        self.assertEqual(remaining, 0)
        self.assertEqual(retry_after, 60)

        # Different IP is unaffected
        allowed_other, _, remaining_other, _, _ = limiter.check("5.6.7.8", "default")
        self.assertTrue(allowed_other)
        self.assertEqual(remaining_other, 2)

        # Different bucket for same IP is unaffected
        allowed_auth, _, remaining_auth, _, _ = limiter.check("1.2.3.4", "auth")
        self.assertTrue(allowed_auth)
        self.assertEqual(remaining_auth, 1)

        # Advance past window: IP is allowed again
        clock.advance(60.1)
        allowed_after, _, remaining_after, _, _ = limiter.check("1.2.3.4", "default")
        self.assertTrue(allowed_after)
        self.assertEqual(remaining_after, 2)

    def test_stale_keys_are_cleaned_up(self):
        clock = FakeClock(1000.0)
        limiter = SlidingWindowRateLimiter(
            window_seconds=10,
            default_limit=5,
            time_func=clock,
            cleanup_interval=20,
        )
        limiter.check("10.0.0.1", "default")
        self.assertIn(("10.0.0.1", "default"), limiter._requests)

        clock.advance(25)
        limiter.check("10.0.0.2", "default")
        self.assertNotIn(("10.0.0.1", "default"), limiter._requests)
        self.assertIn(("10.0.0.2", "default"), limiter._requests)


class TestRateLimitMiddleware(unittest.TestCase):
    def _create_app(self, default_limit=3, auth_limit=2, upload_limit=4, enabled=True):
        clock = FakeClock(2000.0)
        limiter = SlidingWindowRateLimiter(
            window_seconds=60,
            default_limit=default_limit,
            auth_limit=auth_limit,
            upload_limit=upload_limit,
            time_func=clock,
        )
        app = FastAPI()
        app.add_middleware(RateLimitMiddleware, limiter=limiter, enabled=enabled)
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["http://localhost:3000"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=[
                "X-RateLimit-Limit",
                "X-RateLimit-Remaining",
                "X-RateLimit-Reset",
                "Retry-After",
            ],
        )

        @app.get("/patients")
        def patients():
            return {"ok": True}

        @app.post("/auth/login")
        def login():
            return {"ok": True}

        @app.post("/scan/upload/123/chunk")
        def chunk():
            return {"ok": True}

        return app, clock

    def test_default_limit_headers_and_429_with_cors(self):
        app, clock = self._create_app(default_limit=2)
        client = TestClient(app)

        r1 = client.get("/patients", headers={"Origin": "http://localhost:3000", "X-Forwarded-For": "203.0.113.10, 10.0.0.1"})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.headers["X-RateLimit-Limit"], "2")
        self.assertEqual(r1.headers["X-RateLimit-Remaining"], "1")

        r2 = client.get("/patients", headers={"Origin": "http://localhost:3000", "X-Forwarded-For": "203.0.113.10"})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.headers["X-RateLimit-Remaining"], "0")

        r3 = client.get("/patients", headers={"Origin": "http://localhost:3000", "X-Forwarded-For": "203.0.113.10"})
        self.assertEqual(r3.status_code, 429)
        self.assertEqual(r3.json()["detail"], "Too many requests. Please try again later.")
        self.assertIn("Retry-After", r3.headers)
        # CORS header must still be present on 429 responses
        self.assertEqual(r3.headers.get("access-control-allow-origin"), "http://localhost:3000")

        # Another IP using CF-Connecting-IP is still allowed
        r_other = client.get("/patients", headers={"CF-Connecting-IP": "198.51.100.7"})
        self.assertEqual(r_other.status_code, 200)

        # After window expires, first IP recovers
        clock.advance(61)
        r_recovered = client.get("/patients", headers={"X-Forwarded-For": "203.0.113.10"})
        self.assertEqual(r_recovered.status_code, 200)

    def test_auth_bucket_has_stricter_limit(self):
        app, _ = self._create_app(default_limit=10, auth_limit=2)
        client = TestClient(app)

        self.assertEqual(client.post("/auth/login", headers={"CF-Connecting-IP": "1.1.1.1"}).status_code, 200)
        self.assertEqual(client.post("/auth/login", headers={"CF-Connecting-IP": "1.1.1.1"}).status_code, 200)
        r3 = client.post("/auth/login", headers={"CF-Connecting-IP": "1.1.1.1"})
        self.assertEqual(r3.status_code, 429)
        self.assertEqual(r3.headers["X-RateLimit-Limit"], "2")

        # General endpoint still works for that IP
        self.assertEqual(client.get("/patients", headers={"CF-Connecting-IP": "1.1.1.1"}).status_code, 200)

    def test_options_preflight_not_rate_limited(self):
        app, _ = self._create_app(default_limit=1)
        client = TestClient(app)

        for _ in range(5):
            r = client.options(
                "/patients",
                headers={
                    "Origin": "http://localhost:3000",
                    "Access-Control-Request-Method": "GET",
                },
            )
            self.assertEqual(r.status_code, 200)

    def test_disabled_rate_limiter_allows_all(self):
        app, _ = self._create_app(default_limit=1, enabled=False)
        client = TestClient(app)

        for _ in range(5):
            self.assertEqual(client.get("/patients").status_code, 200)


if __name__ == "__main__":
    unittest.main()
