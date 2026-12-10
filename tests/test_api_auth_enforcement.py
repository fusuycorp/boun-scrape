"""Regression tests: unauthenticated requests must be rejected on protected v1 routes."""

import pytest
from httpx import ASGITransport, AsyncClient

from boun_scrape.api.app import create_app
from boun_scrape.config import Settings


@pytest.fixture
def app(tmp_path):
    db_file = tmp_path / "auth_enforcement_test.db"
    settings = Settings(
        db_path=str(db_file),
        admin_password_hash="$2b$12$AWoniBnnbFfjVI3tldX2wuOPEVNmik7mwrsM88M6C0ARftQv9WvvG",
        jwt_secret_key="test_secret_key_for_jwt_testing_purposes_only",
    )
    return create_app(settings)


@pytest.mark.asyncio
async def test_scraper_routes_require_auth(app) -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.post("/api/v1/scraper/trigger", json={})).status_code == 401
        assert (await client.get("/api/v1/scraper/coverage")).status_code == 401
        assert (await client.get("/api/v1/scraper/coverage/master")).status_code == 401
        assert (await client.get("/api/v1/scraper/status")).status_code == 401
        assert (await client.get("/api/v1/scraper/schedule")).status_code == 401
        assert (await client.post("/api/v1/scraper/schedule", json={})).status_code == 401
        assert (await client.post("/api/v1/scraper/start-daemon")).status_code == 401
        assert (await client.post("/api/v1/scraper/stop-daemon")).status_code == 401
        assert (await client.post("/api/v1/scraper/stop")).status_code == 401
        assert (await client.get("/api/v1/scraper/logs")).status_code == 401
        assert (await client.get("/api/v1/scraper/config")).status_code == 401
        assert (await client.post("/api/v1/scraper/config", json={"cookies": "x"})).status_code == 401


@pytest.mark.asyncio
async def test_quota_routes_require_auth(app) -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/v1/quota?abbr=CMPE&code=150")
        assert resp.status_code == 401

        resp = await client.post("/api/v1/quota/batch", json={"items": []})
        assert resp.status_code == 401


@pytest.mark.asyncio
async def test_login_rate_limited_after_repeated_failures(app) -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(5):
            resp = await client.post(
                "/api/v1/auth/login", data={"username": "admin", "password": "wrong"}
            )
            assert resp.status_code == 401

        resp = await client.post(
            "/api/v1/auth/login", data={"username": "admin", "password": "wrong"}
        )
        assert resp.status_code == 429


@pytest.mark.asyncio
async def test_auth_me_requires_auth(app) -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/auth/me")).status_code == 401


@pytest.mark.asyncio
async def test_login_and_me_round_trip(app) -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        fail_res = await client.post(
            "/api/v1/auth/login", data={"username": "admin", "password": "wrongpassword"}
        )
        assert fail_res.status_code == 401

        login_res = await client.post(
            "/api/v1/auth/login", data={"username": "admin", "password": "admin"}
        )
        assert login_res.status_code == 200
        token = login_res.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        me_res = await client.get("/api/v1/auth/me", headers=headers)
        assert me_res.status_code == 200
        assert me_res.json()["username"] == "admin"


@pytest.mark.asyncio
async def test_login_rate_limiting_ip_spoofing_prevented(app) -> None:
    """Verify that prepending fake IPs to X-Forwarded-For does not bypass rate limiting."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Client tries sending distinct fake leftmost IPs, but actual upstream peer is 203.0.113.10
        for i in range(5):
            headers = {"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.10"}
            resp = await client.post(
                "/api/v1/auth/login",
                data={"username": "admin", "password": "wrong"},
                headers=headers,
            )
            assert resp.status_code == 401

        # 6th attempt with another spoofed IP prefix must be blocked because real client is 203.0.113.10
        headers = {"X-Forwarded-For": "10.0.0.99, 203.0.113.10"}
        resp = await client.post(
            "/api/v1/auth/login",
            data={"username": "admin", "password": "wrong"},
            headers=headers,
        )
        assert resp.status_code == 429


@pytest.mark.asyncio
async def test_httponly_cookie_auth_csrf_and_logout(app) -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Behind TLS-terminating proxy, cookie sets Secure flag
        https_login = await client.post(
            "/api/v1/auth/login",
            data={"username": "admin", "password": "admin"},
            headers={"X-Forwarded-Proto": "https"},
        )
        assert https_login.status_code == 200
        https_cookie_hdr = https_login.headers.get("set-cookie", "")
        assert "boun_admin_token=" in https_cookie_hdr
        assert "HttpOnly" in https_cookie_hdr
        assert "SameSite=strict" in https_cookie_hdr or "SameSite=Strict" in https_cookie_hdr
        assert "Secure" in https_cookie_hdr

    # Plain HTTP local session round-trip using browser cookie jar (no Authorization header)
    async with AsyncClient(transport=transport, base_url="http://test") as cookie_client:
        login_res = await cookie_client.post(
            "/api/v1/auth/login",
            data={"username": "admin", "password": "admin"},
        )
        assert login_res.status_code == 200
        assert "access_token" in login_res.json()
        assert cookie_client.cookies.get("boun_admin_token")

        # GET succeeds with cookie
        me_res = await cookie_client.get("/api/v1/auth/me")
        assert me_res.status_code == 200
        assert me_res.json()["username"] == "admin"

        # Unsafe POST without Origin/Referer must be rejected (CSRF guard)
        no_origin_res = await cookie_client.post("/api/v1/scraper/stop")
        assert no_origin_res.status_code == 403

        # Unsafe POST with cross-origin Origin must be rejected
        bad_origin_res = await cookie_client.post(
            "/api/v1/scraper/stop",
            headers={"Origin": "https://evil.example"},
        )
        assert bad_origin_res.status_code == 403

        # Unsafe POST with matching same-origin Origin succeeds
        same_origin_res = await cookie_client.post(
            "/api/v1/scraper/stop",
            headers={"Origin": "http://test"},
        )
        assert same_origin_res.status_code == 200

        # Unsafe POST with matching same-origin Referer (and no Origin) succeeds
        same_referer_res = await cookie_client.post(
            "/api/v1/scraper/stop",
            headers={"Referer": "http://test/admin/scraper"},
        )
        assert same_referer_res.status_code == 200

        # Logout clears the cookie in client cookie jar
        logout_res = await cookie_client.post("/api/v1/auth/logout")
        assert logout_res.status_code == 200
        assert logout_res.json()["status"] == "logged_out"
        logout_cookie_hdr = logout_res.headers.get("set-cookie", "")
        assert "boun_admin_token=" in logout_cookie_hdr
        assert "Max-Age=0" in logout_cookie_hdr or "expires=" in logout_cookie_hdr.lower()

        me_after_logout = await cookie_client.get("/api/v1/auth/me")
        assert me_after_logout.status_code == 401

