import time
from pathlib import Path

import jwt
import pytest
from alembic import command
from fastapi.testclient import TestClient

from multiclaw.cli import alembic_config

KEY = "mobile-auth-jwt-key-material-1234567890"
CODE = "123456"


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'app.db'}"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTICLAW_DATABASE__DRIVER", "sqlite")
    monkeypatch.setenv("MULTICLAW_DATABASE__PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("MULTICLAW_DATABASE__URL", _sqlite_url(tmp_path))
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", KEY)
    monkeypatch.setenv("MULTICLAW_EMAIL__PROVIDER", "resend")
    monkeypatch.setenv("MULTICLAW_RESEND__MOCK", "true")
    command.upgrade(alembic_config(database_url=_sqlite_url(tmp_path)), "head")
    from multiclaw.server import app

    with TestClient(app) as test_client:
        app.state.auth_forced_code = CODE
        yield test_client


def _login(client: TestClient, email: str = "m@example.com", platform: str = "ios") -> dict:
    # No Origin / cookies: native clients do not send them.
    assert client.post("/api/auth/mobile/send-code", json={"email": email}).status_code == 200
    response = client.post(
        "/api/auth/mobile/verify",
        json={"email": email, "code": CODE, "device_name": "Test Phone", "platform": platform},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_bootstrap_is_public_and_minimal(client):
    response = client.get("/api/mobile/bootstrap")
    assert response.status_code == 200
    assert set(response.json()) == {"app_name", "api_version", "auth_modes", "min_mobile_version"}


def test_mobile_login_never_sets_cookies(client):
    client.post("/api/auth/mobile/send-code", json={"email": "m@example.com"})
    response = client.post(
        "/api/auth/mobile/verify",
        json={"email": "m@example.com", "code": CODE, "platform": "android"},
    )
    assert response.status_code == 200
    assert "set-cookie" not in response.headers
    assert response.json()["token_type"] == "Bearer"


def test_bearer_can_read_and_write_without_csrf(client):
    token = _login(client)["access_token"]
    created = client.post("/api/sessions", json={"title": "hi"}, headers=_bearer(token))
    assert created.status_code == 200, created.text
    listed = client.get("/api/sessions", headers=_bearer(token))
    assert listed.status_code == 200
    assert [s["title"] for s in listed.json()] == ["hi"]


def test_no_token_and_garbage_token_are_rejected(client):
    assert client.get("/api/sessions").status_code == 401
    assert client.get("/api/sessions", headers=_bearer("garbage")).status_code == 401
    assert client.post("/api/sessions", json={}, headers=_bearer("garbage")).status_code == 401


def test_bearer_with_any_auth_cookie_falls_back_to_strict_csrf_track(client):
    token = _login(client)["access_token"]
    client.cookies.set("csrf_token", "attacker-controlled")
    response = client.post("/api/sessions", json={"title": "x"}, headers=_bearer(token))
    assert response.status_code == 403
    assert response.json()["detail"] == "CSRF validation failed"
    # Safe methods on the cookie track do not authenticate via the header.
    assert client.get("/api/sessions", headers=_bearer(token)).status_code == 401


def test_mobile_token_is_rejected_when_replayed_as_cookie(client):
    token = _login(client)["access_token"]
    client.cookies.set("token", token)
    assert client.get("/api/sessions").status_code == 401


def test_browser_token_is_rejected_as_bearer(client):
    client.cookies.set("csrf_token", "c")
    web_headers = {"Origin": "http://testserver", "X-CSRF-Token": "c"}
    client.post("/api/auth/send-code", json={"email": "web@example.com"}, headers=web_headers)
    verified = client.post(
        "/api/auth/verify",
        json={"email": "web@example.com", "code": CODE},
        headers=web_headers,
    )
    assert verified.status_code == 200
    cookie_token = client.cookies.get("token")
    client.cookies.clear()
    assert client.get("/api/sessions", headers=_bearer(cookie_token)).status_code == 401


def test_wrong_audience_and_expired_tokens_rejected(client):
    good = _login(client)
    claims = jwt.decode(good["access_token"], KEY, algorithms=["HS256"], audience="multiclaw-api")
    wrong_aud = jwt.encode({**claims, "aud": "other"}, KEY, algorithm="HS256")
    expired = jwt.encode({**claims, "exp": int(time.time()) - 10}, KEY, algorithm="HS256")
    no_jti = jwt.encode({k: v for k, v in claims.items() if k != "jti"}, KEY, algorithm="HS256")
    bad_epoch = jwt.encode({**claims, "auth_epoch": claims["auth_epoch"] + 1}, KEY, algorithm="HS256")
    forged_jti = jwt.encode({**claims, "jti": "00000000-0000-0000-0000-000000000000"}, KEY, algorithm="HS256")
    for token in (wrong_aud, expired, no_jti, bad_epoch, forged_jti):
        assert client.get("/api/sessions", headers=_bearer(token)).status_code == 401
    assert client.get("/api/sessions", headers=_bearer(good["access_token"])).status_code == 200


def test_logout_revokes_only_current_device(client):
    first = _login(client, platform="ios")["access_token"]
    second = _login(client, platform="android")["access_token"]
    assert client.post("/api/auth/mobile/logout", headers=_bearer(first)).status_code == 200
    assert client.get("/api/sessions", headers=_bearer(first)).status_code == 401
    assert client.get("/api/sessions", headers=_bearer(second)).status_code == 200


def test_logout_requires_valid_token(client):
    assert client.post("/api/auth/mobile/logout").status_code == 401


def test_reauth_issues_fresh_iat_for_same_session(client):
    first = _login(client)
    response = client.post(
        "/api/auth/mobile/reauth",
        json={"email": "m@example.com", "code": CODE},
        headers=_bearer(first["access_token"]),
    )
    # Code was consumed at login; request a new one first.
    assert response.status_code == 401
    client.post("/api/auth/mobile/send-code", json={"email": "m@example.com"})
    response = client.post(
        "/api/auth/mobile/reauth",
        json={"email": "m@example.com", "code": CODE},
        headers=_bearer(first["access_token"]),
    )
    assert response.status_code == 200, response.text
    new = response.json()
    assert "set-cookie" not in response.headers
    old_claims = jwt.decode(first["access_token"], KEY, algorithms=["HS256"], audience="multiclaw-api")
    new_claims = jwt.decode(new["access_token"], KEY, algorithms=["HS256"], audience="multiclaw-api")
    assert new_claims["jti"] == old_claims["jti"]
    assert new_claims["exp"] == old_claims["exp"]
    assert new_claims["iat"] >= old_claims["iat"]


def test_reauth_rejects_other_email_and_anonymous(client):
    token = _login(client)["access_token"]
    client.post("/api/auth/mobile/send-code", json={"email": "other@example.com"})
    other = client.post(
        "/api/auth/mobile/reauth",
        json={"email": "other@example.com", "code": CODE},
        headers=_bearer(token),
    )
    assert other.status_code == 401
    anonymous = client.post(
        "/api/auth/mobile/reauth", json={"email": "m@example.com", "code": CODE}
    )
    assert anonymous.status_code == 401


def test_verify_rejects_bad_code_and_platform(client):
    client.post("/api/auth/mobile/send-code", json={"email": "m@example.com"})
    bad = client.post(
        "/api/auth/mobile/verify",
        json={"email": "m@example.com", "code": "000000", "platform": "ios"},
    )
    assert bad.status_code == 401
    fmt = client.post(
        "/api/auth/mobile/verify",
        json={"email": "m@example.com", "code": "abc", "platform": "ios"},
    )
    assert fmt.status_code == 422
    plat = client.post(
        "/api/auth/mobile/verify",
        json={"email": "m@example.com", "code": CODE, "platform": "windows"},
    )
    assert plat.status_code == 422


def test_tenants_are_isolated_over_bearer(client):
    a = _login(client, "a@example.com")["access_token"]
    b = _login(client, "b@example.com")["access_token"]
    created = client.post("/api/sessions", json={"title": "secret"}, headers=_bearer(a)).json()
    assert client.get("/api/sessions", headers=_bearer(b)).json() == []
    other = client.get(f"/api/sessions/{created['id']}/messages", headers=_bearer(b))
    assert other.status_code == 404
