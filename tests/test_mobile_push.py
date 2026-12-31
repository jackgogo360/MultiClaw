import base64
import json
from pathlib import Path

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import select

from multiclaw.cli import alembic_config
from multiclaw.config.settings import MobileSettings
from multiclaw.mobile.push import MobilePushService, build_push_message
from multiclaw.runtime.background import BackgroundRunManager
from multiclaw.storage.schema import mobile_push_devices
from multiclaw.stream import DataStreamEncoder
from multiclaw.tenancy.context import TenantContext

KEY = "mobile-push-jwt-key-material-1234567890"
CODE = "123456"
TOKEN_A = "ExponentPushToken[aaaaaaaaaaaaaaaaaaaaaa]"
TOKEN_B = "ExponentPushToken[bbbbbbbbbbbbbbbbbbbbbb]"


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'app.db'}"


def _keyring_b64() -> str:
    return base64.b64encode(
        json.dumps(
            {"active_key_version": 1, "keys": {"1": base64.b64encode(bytes(range(32))).decode("ascii")}}
        ).encode("utf-8")
    ).decode("ascii")


def _make_client(tmp_path, monkeypatch, *, push_enabled: bool):
    monkeypatch.setenv("MULTICLAW_DATABASE__DRIVER", "sqlite")
    monkeypatch.setenv("MULTICLAW_DATABASE__PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("MULTICLAW_DATABASE__URL", _sqlite_url(tmp_path))
    monkeypatch.setenv("MULTICLAW_AUTH_JWT_SIGNING_KEY", KEY)
    monkeypatch.setenv("MULTICLAW_EMAIL__PROVIDER", "resend")
    monkeypatch.setenv("MULTICLAW_RESEND__MOCK", "true")
    monkeypatch.setenv("MULTICLAW_SECRETS_KEYRING_B64", _keyring_b64())
    monkeypatch.setenv("MULTICLAW_MOBILE__PUSH_ENABLED", "true" if push_enabled else "false")
    command.upgrade(alembic_config(database_url=_sqlite_url(tmp_path)), "head")
    from multiclaw.server import app

    return app


@pytest.fixture
def client(tmp_path, monkeypatch):
    app = _make_client(tmp_path, monkeypatch, push_enabled=True)
    with TestClient(app) as test_client:
        app.state.auth_forced_code = CODE
        yield test_client


@pytest.fixture
def disabled_client(tmp_path, monkeypatch):
    app = _make_client(tmp_path, monkeypatch, push_enabled=False)
    with TestClient(app) as test_client:
        app.state.auth_forced_code = CODE
        yield test_client


def _login(client: TestClient, email: str = "m@example.com", platform: str = "ios") -> dict:
    assert client.post("/api/auth/mobile/send-code", json={"email": email}).status_code == 200
    response = client.post(
        "/api/auth/mobile/verify",
        json={"email": email, "code": CODE, "device_name": "Phone", "platform": platform},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _register(client: TestClient, token: str, push_token: str = TOKEN_A, **extra):
    return client.post(
        "/api/mobile/devices/register",
        json={"token": push_token, **extra},
        headers=_bearer(token),
    )


def _rows(client: TestClient) -> list[dict]:
    database = client.app.state.database

    async def fetch():
        async with database.connect() as conn:
            result = await conn.execute(select(mobile_push_devices))
            return [dict(row) for row in result.mappings()]

    return client.portal.call(fetch)


def test_register_requires_mobile_bearer_session(client):
    # Anonymous writes are stopped by the middleware (CSRF before auth).
    assert client.post("/api/mobile/devices/register", json={"token": TOKEN_A}).status_code in {401, 403}
    assert client.get("/api/mobile/devices/current").status_code == 401
    # A browser cookie session cannot register push devices.
    client.cookies.set("csrf_token", "c")
    web_headers = {"Origin": "http://testserver", "X-CSRF-Token": "c"}
    client.post("/api/auth/send-code", json={"email": "web@example.com"}, headers=web_headers)
    verified = client.post(
        "/api/auth/verify", json={"email": "web@example.com", "code": CODE}, headers=web_headers
    )
    assert verified.status_code == 200
    response = client.post("/api/mobile/devices/register", json={"token": TOKEN_A}, headers=web_headers)
    assert response.status_code == 403


def test_register_rejected_when_push_disabled(disabled_client):
    token = _login(disabled_client)["access_token"]
    assert _register(disabled_client, token).status_code == 503


def test_register_validates_token_and_events(client):
    token = _login(client)["access_token"]
    assert _register(client, token, push_token="not-a-token").status_code == 422
    assert _register(client, token, events=["shell_output"]).status_code == 422


def test_register_is_idempotent_and_never_echoes_token(client):
    token = _login(client, platform="android")["access_token"]
    first = _register(client, token, events=["failed", "completed", "failed"])
    assert first.status_code == 200, first.text
    body = first.json()
    assert TOKEN_A not in first.text
    assert body["platform"] == "android"
    assert body["events"] == ["completed", "failed"]
    second = _register(client, token, push_token=TOKEN_B)
    assert second.json()["device_id"] == body["device_id"]
    rows = _rows(client)
    assert len(rows) == 1
    assert TOKEN_B.encode() not in rows[0]["ciphertext"]
    current = client.get("/api/mobile/devices/current", headers=_bearer(token))
    assert current.json()["device_id"] == body["device_id"]


def test_token_moves_to_new_session_and_logout_removes_device(client):
    first = _login(client)["access_token"]
    second = _login(client)["access_token"]
    _register(client, first)
    moved = _register(client, second)
    assert moved.status_code == 200
    assert len(_rows(client)) == 1
    assert client.get("/api/mobile/devices/current", headers=_bearer(first)).json() is None
    assert client.post("/api/auth/mobile/logout", headers=_bearer(second)).status_code == 200
    assert _rows(client) == []


def test_update_and_delete_are_owner_scoped(client):
    owner = _login(client, "a@example.com")["access_token"]
    other = _login(client, "b@example.com")["access_token"]
    device_id = _register(client, owner).json()["device_id"]
    path = f"/api/mobile/devices/{device_id}"
    assert client.patch(path, json={"enabled": False}, headers=_bearer(other)).status_code == 404
    assert client.delete(path, headers=_bearer(other)).status_code == 404
    patched = client.patch(path, json={"enabled": False, "events": ["awaiting_user"]}, headers=_bearer(owner))
    assert patched.status_code == 200
    assert patched.json()["enabled"] is False
    assert patched.json()["events"] == ["awaiting_user"]
    assert client.delete(path, headers=_bearer(owner)).status_code == 200
    assert _rows(client) == []


def _capturing_service(client: TestClient, responder) -> tuple[MobilePushService, list[list[dict]]]:
    sent: list[list[dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        sent.append(payload)
        return responder(payload)

    service = MobilePushService(
        database=client.app.state.database,
        settings=MobileSettings(push_enabled=True),
        keyring=client.app.state.mobile_push.keyring,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return service, sent


def _ok(payload):
    return httpx.Response(200, json={"data": [{"status": "ok", "id": "t"} for _ in payload]})


def test_notify_sends_desensitized_payload_to_active_devices(client):
    login = _login(client)
    _register(client, login["access_token"])
    service, sent = _capturing_service(client, _ok)
    delivered = client.portal.call(
        lambda: service.notify(
            login["user_id"],
            "awaiting_user",
            session_id="session-1",
            run_id="run-1",
            approval_id="../../etc/passwd",
        )
    )
    assert delivered == 1
    [message] = sent[0]
    assert message["to"] == TOKEN_A
    assert set(message) == {"to", "title", "body", "data", "sound", "priority"}
    # Unsafe identifiers are dropped rather than forwarded.
    assert message["data"] == {"event": "awaiting_user", "session_id": "session-1", "run_id": "run-1"}


def test_notify_skips_unsubscribed_disabled_and_revoked_devices(client):
    login = _login(client)
    device_id = _register(client, login["access_token"], events=["failed"]).json()["device_id"]
    service, sent = _capturing_service(client, _ok)
    notify = lambda event: client.portal.call(  # noqa: E731
        lambda: service.notify(login["user_id"], event, session_id="s")
    )
    assert notify("completed") == 0
    client.patch(f"/api/mobile/devices/{device_id}", json={"enabled": False}, headers=_bearer(login["access_token"]))
    assert notify("failed") == 0
    client.patch(f"/api/mobile/devices/{device_id}", json={"enabled": True}, headers=_bearer(login["access_token"]))
    assert notify("failed") == 1
    client.post("/api/auth/mobile/logout", headers=_bearer(login["access_token"]))
    assert notify("failed") == 0
    assert len(sent) == 1


def test_device_not_registered_disables_device(client):
    login = _login(client)
    _register(client, login["access_token"])
    service, _ = _capturing_service(
        client,
        lambda payload: httpx.Response(
            200, json={"data": [{"status": "error", "details": {"error": "DeviceNotRegistered"}}]}
        ),
    )
    assert client.portal.call(lambda: service.notify(login["user_id"], "completed", session_id="s")) == 0
    assert _rows(client)[0]["enabled"] == 0


def test_build_push_message_has_fixed_text_only():
    message = build_push_message(TOKEN_A, "completed", session_id="abc", run_id=None)
    assert message["title"] and message["body"]
    assert message["data"] == {"event": "completed", "session_id": "abc"}


class _RecordingNotifier:
    def __init__(self):
        self.approvals: list[str | None] = []
        self.finished: list[bool] = []

    def approval_requested(self, context, approval_id):
        self.approvals.append(approval_id)

    def run_finished(self, context, *, failed):
        self.finished.append(failed)


def test_background_manager_reports_approvals_and_errors():
    manager = BackgroundRunManager.__new__(BackgroundRunManager)
    manager.run_notifier = _RecordingNotifier()
    context = TenantContext(tenant_id="t", workspace_id="w", session_id="s", run_id="r")
    encoder = DataStreamEncoder()
    assert manager._observe_chunk(context, encoder.tool_approval_request("ap-1", "call-1")) is False
    assert manager._observe_chunk(context, encoder.error("boom")) is True
    assert manager._observe_chunk(context, encoder.finish("stop")) is False
    assert manager.run_notifier.approvals == ["ap-1"]
    manager._notify_finished(context, failed=True)
    assert manager.run_notifier.finished == [True]
