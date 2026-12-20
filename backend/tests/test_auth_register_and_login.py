import sys
from pathlib import Path
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from database import base, get_db
from auth.auth_router import router as auth_router
import model  # noqa: F401 - registers ORM models on metadata


class TestAuthRegisterAndLogin(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        base.metadata.create_all(bind=self.engine)
        self.TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        app = FastAPI()
        app.include_router(auth_router, prefix="/auth")

        def override_get_db():
            db = self.TestingSessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

    def tearDown(self):
        base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_register_sets_session_cookie_and_authenticates_immediately(self):
        res = self.client.post(
            "/auth/register",
            json={
                "email": "newvet@example.com",
                "password": "secretpassword123",
                "name": "newvet",
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"message": "register success"})
        self.assertIn("session_id", res.cookies)
        set_cookie = res.headers.get("set-cookie", "").lower()
        self.assertIn("httponly", set_cookie)
        self.assertIn("samesite=lax", set_cookie)

        # Immediately calling /auth/me with the cookie from register should succeed
        me_res = self.client.get("/auth/me")
        self.assertEqual(me_res.status_code, 200)
        me_data = me_res.json()
        self.assertEqual(me_data["email"], "newvet@example.com")
        self.assertEqual(me_data["name"], "newvet")

    def test_register_with_remember_me_sets_max_age(self):
        res = self.client.post(
            "/auth/register",
            json={
                "email": "remember@example.com",
                "password": "secretpassword123",
                "name": "remember",
                "remember_me": True,
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("max-age=2592000", res.headers.get("set-cookie", "").lower())

    def test_register_duplicate_email_fails(self):
        payload = {
            "email": "dup@example.com",
            "password": "secretpassword123",
            "name": "dup",
        }
        self.assertEqual(self.client.post("/auth/register", json=payload).status_code, 200)
        res2 = self.client.post("/auth/register", json=payload)
        self.assertEqual(res2.status_code, 400)
        self.assertEqual(res2.json()["detail"], "Email already exists")

    def test_login_and_logout_flow(self):
        self.client.post(
            "/auth/register",
            json={
                "email": "vet@example.com",
                "password": "mypassword",
                "name": "vet",
            },
        )
        self.client.cookies.clear()

        # Wrong password -> 401
        bad = self.client.post(
            "/auth/login",
            json={"email": "vet@example.com", "password": "wrong"},
        )
        self.assertEqual(bad.status_code, 401)

        # Correct password -> 200 + session cookie
        good = self.client.post(
            "/auth/login",
            json={"email": "vet@example.com", "password": "mypassword", "remember_me": True},
        )
        self.assertEqual(good.status_code, 200)
        self.assertIn("session_id", good.cookies)
        self.assertEqual(self.client.get("/auth/me").status_code, 200)

        # Logout invalidates session
        out = self.client.post("/auth/logout")
        self.assertEqual(out.status_code, 200)
        self.assertEqual(self.client.get("/auth/me").status_code, 401)


if __name__ == "__main__":
    unittest.main()
