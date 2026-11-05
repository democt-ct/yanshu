"""外部来源登录态测试（批次 6a-2）：加解密、存取、状态与解绑接口。"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_current_user
from app.main import app
from app.models.external_auth import UserExternalAuth
from app.models.user import User
from app.services import external_auth_service as svc

USER_ID = UUID("550e8400-e29b-41d4-a716-446655440051")
STATE = {
    "cookies": [
        {
            "name": "JSESSIONID",
            "value": "secret-session-value",
            "domain": ".x-mol.com",
            "path": "/",
        }
    ],
    "origins": [],
}


class TestCrypto:
    def test_roundtrip(self):
        token = svc.encrypt_storage_state(STATE, secret_key="unit-test-secret")
        assert "secret-session-value" not in token
        assert svc.decrypt_storage_state(token, secret_key="unit-test-secret") == STATE

    def test_wrong_key_fails(self):
        token = svc.encrypt_storage_state(STATE, secret_key="key-a")
        with pytest.raises(ValueError):
            svc.decrypt_storage_state(token, secret_key="key-b")

    def test_tampered_token_fails(self):
        token = svc.encrypt_storage_state(STATE, secret_key="key-a")
        with pytest.raises(ValueError):
            svc.decrypt_storage_state(token[:-4] + "AAAA", secret_key="key-a")


def _db_with_row(row):
    db = MagicMock(spec=AsyncSession)
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.delete = AsyncMock()
    db.add = MagicMock()
    return db


class TestService:
    @pytest.mark.asyncio
    async def test_save_insert_encrypts_and_activates(self, monkeypatch):
        monkeypatch.setattr(svc, "encrypt_storage_state", lambda state: "ENC")
        db = _db_with_row(None)
        row = await svc.save_storage_state(db, user_id=USER_ID, source="xmol", state=STATE)
        assert row.storage_state_enc == "ENC"
        assert row.status == svc.STATUS_ACTIVE
        assert row.bound_at is not None
        db.add.assert_called_once_with(row)
        db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_save_existing_updates_and_rebinds(self):
        row = UserExternalAuth(
            user_id=USER_ID,
            source="xmol",
            storage_state_enc="OLD",
            status=svc.STATUS_EXPIRED,
            bound_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        db = _db_with_row(row)
        saved = await svc.save_storage_state(db, user_id=USER_ID, source="xmol", state=STATE)
        assert saved is row
        assert saved.storage_state_enc != "OLD"
        assert saved.status == svc.STATUS_ACTIVE
        assert svc.decrypt_storage_state(saved.storage_state_enc) == STATE
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_status_unbound(self):
        db = _db_with_row(None)
        status = await svc.get_binding_status(db, user_id=USER_ID, source="xmol")
        assert status == {
            "source": "xmol",
            "bound": False,
            "status": None,
            "bound_at": None,
        }

    @pytest.mark.asyncio
    async def test_status_bound(self):
        row = UserExternalAuth(
            user_id=USER_ID,
            source="xmol",
            storage_state_enc="X",
            status=svc.STATUS_ACTIVE,
            bound_at=datetime(2026, 11, 5, 9, 30, tzinfo=UTC),
        )
        db = _db_with_row(row)
        status = await svc.get_binding_status(db, user_id=USER_ID, source="xmol")
        assert status["bound"] is True
        assert status["status"] == "active"
        assert status["bound_at"].startswith("2026-11-05T09:30")

    @pytest.mark.asyncio
    async def test_load_storage_state_roundtrip_and_corrupt(self):
        good = UserExternalAuth(
            user_id=USER_ID,
            source="xmol",
            storage_state_enc=svc.encrypt_storage_state(STATE),
            status=svc.STATUS_ACTIVE,
        )
        db = _db_with_row(good)
        assert await svc.load_storage_state(db, user_id=USER_ID, source="xmol") == STATE

        bad = UserExternalAuth(
            user_id=USER_ID, source="xmol", storage_state_enc="not-a-token"
        )
        db_bad = _db_with_row(bad)
        assert await svc.load_storage_state(db_bad, user_id=USER_ID, source="xmol") is None

    @pytest.mark.asyncio
    async def test_mark_expired_and_delete(self):
        row = UserExternalAuth(
            user_id=USER_ID,
            source="xmol",
            storage_state_enc="X",
            status=svc.STATUS_ACTIVE,
        )
        db = _db_with_row(row)
        assert await svc.mark_expired(db, user_id=USER_ID, source="xmol") is True
        assert row.status == svc.STATUS_EXPIRED

        db2 = _db_with_row(row)
        assert await svc.delete_auth(db2, user_id=USER_ID, source="xmol") is True
        db2.delete.assert_awaited_once_with(row)

        db3 = _db_with_row(None)
        assert await svc.mark_expired(db3, user_id=USER_ID, source="xmol") is False
        assert await svc.delete_auth(db3, user_id=USER_ID, source="xmol") is False


@pytest.fixture
def mock_user():
    user = MagicMock(spec=User)
    user.id = USER_ID
    user.username = "测试用户"
    user.email = "test@example.com"
    user.role = "student"
    user.research_direction = "computer_vision"
    return user


@pytest.fixture
def client(mock_user):
    async def _mock_user():
        return mock_user

    app.dependency_overrides[get_current_user] = _mock_user
    yield TestClient(app)
    app.dependency_overrides.clear()


class TestEndpoints:
    def test_status_endpoint(self, client):
        payload = {
            "source": "xmol",
            "bound": True,
            "status": "active",
            "bound_at": "2026-11-05T09:30:00+00:00",
        }
        with patch(
            "app.routers.chat.get_binding_status",
            new=AsyncMock(return_value=payload),
        ):
            resp = client.get("/chat/webauth/xmol/status")
        assert resp.status_code == 200
        assert resp.json() == payload

    def test_unbind_endpoint(self, client):
        with patch(
            "app.routers.chat.delete_auth", new=AsyncMock(return_value=True)
        ):
            resp = client.delete("/chat/webauth/xmol")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "removed": True}


class TestProfileBindingPanel:
    def test_profile_renders_bound_state(self, client):
        with patch(
            "app.routers.auth.get_binding_status",
            new=AsyncMock(
                return_value={
                    "source": "xmol",
                    "bound": True,
                    "status": "active",
                    "bound_at": "2026-11-05T09:30:00+00:00",
                }
            ),
        ):
            resp = client.get("/auth/profile")
        assert resp.status_code == 200
        assert "X-MOL 账号绑定" in resp.text
        assert "已绑定" in resp.text
        assert 'id="xmol-bind-btn"' in resp.text
        assert 'id="webauth-modal"' in resp.text

    def test_profile_renders_unbound_state(self, client):
        with patch(
            "app.routers.auth.get_binding_status",
            new=AsyncMock(
                return_value={
                    "source": "xmol",
                    "bound": False,
                    "status": None,
                    "bound_at": None,
                }
            ),
        ):
            resp = client.get("/auth/profile")
        assert resp.status_code == 200
        assert "未绑定" in resp.text
        assert "解除绑定" in resp.text

    def test_profile_survives_status_lookup_failure(self, client):
        with patch(
            "app.routers.auth.get_binding_status",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ):
            resp = client.get("/auth/profile")
        assert resp.status_code == 200
        assert "未绑定" in resp.text
