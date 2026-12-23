import hashlib
import hmac
import json
import sqlite3
import time
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

import pytest
from fastapi import Request
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import get_current_user
from core.booking_service import cancel_booking
from core.config import settings
from core.models import Master, User
from core.security import (
    deterministic_virtual_telegram_id,
    validate_telegram_init_data,
)
from tests.booking_helpers import create_booking


def _make_request() -> Request:
    return Request({"type": "http", "headers": []})


def generate_valid_telegram_init_data(
    bot_token: str,
    user_id: int = 12345678,
    first_name: str = "TestUser",
    auth_date: int = None,
) -> str:
    if auth_date is None:
        auth_date = int(time.time())

    user_dict = {"id": user_id, "first_name": first_name}
    params = {
        "auth_date": str(auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrP2F",
        "user": json.dumps(user_dict, separators=(",", ":")),
    }

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    data_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    params["hash"] = data_hash
    return "&".join(f"{k}={v}" for k, v in params.items())


def test_telegram_init_data_cryptographic_verification():
    token = "987654321:AAFakeTestTokenSecret123"

    # 1. Valid data
    valid_data = generate_valid_telegram_init_data(token, user_id=424242, first_name="Daria")
    parsed = validate_telegram_init_data(valid_data, token)
    assert parsed["user"]["id"] == 424242
    assert parsed["user"]["first_name"] == "Daria"

    # 2. Tampered data
    tampered_data = valid_data.replace("Daria", "Hacker")
    with pytest.raises(ValueError, match="не прошла проверку"):
        validate_telegram_init_data(tampered_data, token)

    # 3. Expired data (older than 24h)
    old_time = int(time.time()) - 90000
    expired_data = generate_valid_telegram_init_data(token, user_id=424242, auth_date=old_time)
    with pytest.raises(ValueError, match="Срок действия сессии"):
        validate_telegram_init_data(expired_data, token)


@pytest.mark.asyncio
async def test_production_rejects_signed_data_without_bot_token(client, monkeypatch):
    from core.config import settings

    monkeypatch.setattr(settings, "dev_mode", False)
    monkeypatch.setattr(settings, "bot_token", "")
    forged = generate_valid_telegram_init_data("", user_id=999000199)
    response = await client.get("/api/me", headers={"X-Telegram-Init-Data": forged})
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_admin_api_rbac_enforcement(client: AsyncClient):
    # 1. Client user (999000101) tries to access admin schedule
    res_client = await client.get(
        "/api/admin/schedule",
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_client.status_code == 403
    assert "Недостаточно прав" in res_client.json()["detail"]

    # 2. Admin user (999000199) accesses admin schedule
    res_admin = await client.get(
        "/api/admin/schedule",
        headers={"X-Dev-User-Id": "999000199"},
    )
    assert res_admin.status_code == 200
    data = res_admin.json()
    assert "bookings" in data
    assert "blocked_intervals" in data


@pytest.mark.asyncio
async def test_client_cannot_cancel_foreign_booking(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=2)
    from datetime import time as time_val

    # Booking belongs to client 1 (999000101)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Дарья",
            client_phone="+79991112233",
            master_id=1,
            service_id=2,
            booking_date=target_date,
            start_time=time_val(11, 0),
        )
    ).booking

    # Client 2 (999000102) attempts to cancel
    with pytest.raises(PermissionError, match="только свои собственные записи"):
        await cancel_booking(
            session=db_session,
            booking_id=booking.id,
            actor_telegram_id=999000102,
            is_admin_action=False,
        )


@pytest.mark.asyncio
async def test_master_role_not_overwritten_by_get_current_user(db_session: AsyncSession):
    from api.auth import get_current_user
    from core.models import User

    master_tg_id = 777000333
    master_user = User(
        telegram_id=master_tg_id,
        full_name="Мастер Анна",
        role="master",
    )
    db_session.add(master_user)
    await db_session.commit()

    user = await get_current_user(request=_make_request(), x_dev_user_id=str(master_tg_id), db=db_session)
    assert user.role == "master"
    assert user.telegram_id == master_tg_id


def generate_valid_init_data(bot_token: str, user_dict: dict, auth_date: int = None) -> str:
    if auth_date is None:
        auth_date = int(time.time())
    params = {
        "auth_date": str(auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps(user_dict, separators=(",", ":")),
    }
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    params["hash"] = calc_hash
    return urlencode(params)


def test_deterministic_virtual_telegram_id_stability():
    """Verify virtual telegram ID generation is stable, deterministic and negative."""
    phone1 = "+7 (999) 111-22-33"
    phone2 = "+79991112233"
    phone3 = "+7 (999) 444-55-66"

    id1 = deterministic_virtual_telegram_id(phone1)
    id2 = deterministic_virtual_telegram_id(phone2)
    id3 = deterministic_virtual_telegram_id(phone3)

    assert id1 < 0
    assert id1 == id2  # Formatting differences normalize to same digits
    assert id1 != id3


def test_production_auth_valid_and_tampered():
    """Verify production HMAC validation works with valid data and rejects forged/expired sessions."""
    from core.security import MAX_AUTH_AGE_SECONDS

    assert MAX_AUTH_AGE_SECONDS == 10800

    token = "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
    user_payload = {"id": 987654321, "first_name": "Anna", "username": "anna_nail"}

    valid_data = generate_valid_init_data(token, user_payload)
    parsed = validate_telegram_init_data(valid_data, token)
    assert parsed["user"]["id"] == 987654321
    assert parsed["user"]["first_name"] == "Anna"

    valid_near_limit = generate_valid_init_data(
        token, user_payload, auth_date=int(time.time()) - (MAX_AUTH_AGE_SECONDS - 60)
    )
    assert validate_telegram_init_data(valid_near_limit, token)["user"]["id"] == 987654321

    tampered_data = valid_data.replace("987654321", "111111111")
    with pytest.raises(ValueError, match="не прошла проверку подлинности"):
        validate_telegram_init_data(tampered_data, token)

    expired_date = int(time.time()) - (MAX_AUTH_AGE_SECONDS + 60)
    expired_data = generate_valid_init_data(token, user_payload, auth_date=expired_date)
    with pytest.raises(ValueError, match="Срок действия сессии Telegram истёк"):
        validate_telegram_init_data(expired_data, token)


def test_validate_telegram_init_data_preserves_signature_in_hmac():
    """Verify initData carrying third-party signature validates HMAC including signature."""
    token = "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
    user_payload = {"id": 987654321, "first_name": "Anna", "username": "anna_nail"}
    auth_date = int(time.time())

    signed_params = {
        "auth_date": str(auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "signature": "mock-ed25519-signature-token",
        "user": json.dumps(user_payload, separators=(",", ":")),
    }
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(signed_params.items()))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    valid_with_sig = urlencode({**signed_params, "hash": calc_hash})
    parsed = validate_telegram_init_data(valid_with_sig, token)
    assert parsed["user"]["id"] == 987654321
    assert parsed["signature"] == "mock-ed25519-signature-token"

    unsigned_params = {k: v for k, v in signed_params.items() if k != "signature"}
    bad_check = "\n".join(f"{k}={v}" for k, v in sorted(unsigned_params.items()))
    bad_hash = hmac.new(secret_key, bad_check.encode("utf-8"), hashlib.sha256).hexdigest()
    forged_sig = urlencode({**signed_params, "hash": bad_hash})
    with pytest.raises(ValueError, match="не прошла проверку подлинности"):
        validate_telegram_init_data(forged_sig, token)


@pytest.mark.asyncio
async def test_security_auto_register_handles_integrity_error():
    """Verify concurrent user registrations gracefully resolve UNIQUE constraint conflicts."""
    db = AsyncMock()
    db.add = MagicMock()
    existing_user = User(id=10, telegram_id=999999, full_name="Concurrent User", role="client", is_active=True)

    first_result = MagicMock()
    first_result.scalar_one_or_none.return_value = None

    second_result = MagicMock()
    second_result.scalar_one_or_none.return_value = existing_user

    db.execute.side_effect = [first_result, second_result]
    original_error = sqlite3.IntegrityError("UNIQUE constraint failed: users.telegram_id")
    original_error.sqlite_errorcode = sqlite3.SQLITE_CONSTRAINT_UNIQUE
    db.commit.side_effect = [IntegrityError("statement", "params", original_error)]

    with patch("core.security.validate_telegram_init_data", return_value={"user": {"id": 999999, "first_name": "Concurrent"}}):
        with patch.object(settings, "bot_token", "real_bot_token"):
            user = await get_current_user(request=_make_request(), x_telegram_init_data="fake_init_data", db=db)
            assert user.id == 10
            assert user.telegram_id == 999999
            assert db.rollback.called


@pytest.mark.asyncio
async def test_auto_register_preserves_unrelated_integrity_error(db_session, monkeypatch):
    await db_session.execute(text(
        "CREATE TEMP TRIGGER reject_user BEFORE INSERT ON users "
        "BEGIN SELECT RAISE(ABORT, 'registration rejected'); END"
    ))
    await db_session.commit()
    monkeypatch.setattr(settings, "bot_token", "test-bot-token")
    monkeypatch.setattr(
        "core.security.validate_telegram_init_data", lambda *_: {"user": {"id": 999999, "first_name": "Client"}}
    )

    with pytest.raises(IntegrityError, match="registration rejected"):
        await get_current_user(request=_make_request(), x_telegram_init_data="test_init_data", db=db_session)

    assert not db_session.in_transaction()


def test_proxy_ip_spoofing_rejected_as_external():
    from core.security import is_proxied_external

    assert is_proxied_external(x_forwarded_for="127.0.0.1, 198.51.100.2") is True
    assert is_proxied_external(x_forwarded_for="198.51.100.2, 127.0.0.1") is True
    assert is_proxied_external(x_real_ip="198.51.100.2") is True

    assert is_proxied_external(x_forwarded_for="127.0.0.1", x_real_ip="127.0.0.1") is False
    assert is_proxied_external(x_forwarded_for="localhost", x_real_ip="::1") is False


@pytest.mark.asyncio
async def test_proxy_ip_spoofing_prevented_against_dev_mode(db_session, monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setattr(settings, "dev_mode", True)
    monkeypatch.setattr(settings, "bot_token", "987654321:ValidLookingBotTokenSecret")

    with pytest.raises(HTTPException) as exc_info:
        await get_current_user(
            request=_make_request(),
            x_forwarded_for="127.0.0.1, 198.51.100.2",
            x_dev_user_id="5568814893",
            db=db_session,
        )
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_api_me_exposes_master_details_for_owner_master(client, db_session):
    master_tg_id = 888777666
    master = Master(
        full_name="Тестовый Владелец-Мастер",
        specialization="Универсал",
        experience_years=7,
        is_active=True,
        telegram_id=master_tg_id,
    )
    db_session.add(master)
    await db_session.commit()
    await db_session.refresh(master)

    res = await client.get("/api/me", headers={"X-Dev-User-Id": str(master_tg_id)})
    assert res.status_code == 200
    data = res.json()
    assert data["telegram_id"] == master_tg_id
    assert data["is_master"] is True
    assert data["master_id"] == master.id


@pytest.mark.asyncio
async def test_external_host_header_blocks_dev_mode_without_forwarded_headers(client: AsyncClient, monkeypatch):
    from core.security import is_proxied_external

    for external_host in ("salon.example.com", "salon.example.com:443"):
        assert is_proxied_external(client_host="127.0.0.1", host_header=external_host) is True

    for local_host in ("127.0.0.1:8080", "[::1]:8080", "localhost:8080"):
        assert is_proxied_external(client_host="127.0.0.1", host_header=local_host) is False

    monkeypatch.setattr(settings, "dev_mode", True)
    monkeypatch.setattr(settings, "bot_token", "987654321:ValidLookingBotTokenSecret")

    blocked = await client.get(
        "/api/me",
        headers={"Host": "salon.example.com", "X-Dev-User-Id": "5568814893"},
    )
    assert blocked.status_code == 401

    allowed = await client.get(
        "/api/me",
        headers={"Host": "127.0.0.1:8080", "X-Dev-User-Id": "5568814893"},
    )
    assert allowed.status_code == 200


@pytest.mark.asyncio
async def test_confirm_and_complete_booking_reject_non_admin_with_accurate_message(
    db_session: AsyncSession,
) -> None:
    from core.booking_service import complete_booking, confirm_booking
    from core.exceptions import DomainPermissionError

    non_admin_id = 999000101
    with pytest.raises(DomainPermissionError, match=r"^Действие разрешено только администратору$"):
        await confirm_booking(db_session, booking_id=1, admin_telegram_id=non_admin_id)
    with pytest.raises(DomainPermissionError, match=r"^Действие разрешено только администратору$"):
        await complete_booking(db_session, booking_id=1, admin_telegram_id=non_admin_id)


@pytest.mark.asyncio
async def test_security_init_data_edge_cases_and_role_sync(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.exceptions import AuthenticationError
    from core.security import (
        _extract_host_name,
        is_proxied_external,
        normalize_phone,
        resolve_request_identity,
        sync_user_admin_role,
    )

    assert _extract_host_name("   ") == ""
    assert _extract_host_name("[::1") == "[::1"
    assert is_proxied_external(client_host="203.0.113.10") is True
    assert normalize_phone("   нет цифр  ") == "нет цифр"

    token = "987654321:ValidLookingBotTokenSecret"
    for bad_init, bad_tok, needle in (
        ("", token, "Пустой initData"),
        ("auth_date=1", "", "Отсутствует токен"),
        ("auth_date=1", token, "Отсутствует параметр hash"),
    ):
        with pytest.raises(ValueError, match=needle):
            validate_telegram_init_data(bad_init, bad_tok)

    def _sign(pairs: dict[str, str]) -> str:
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
        sig = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        return urlencode({**pairs, "hash": sig})

    with pytest.raises(ValueError, match="auth_date"):
        validate_telegram_init_data(_sign({"auth_date": "not-int"}), token)
    with pytest.raises(ValueError, match="JSON"):
        validate_telegram_init_data(_sign({"auth_date": str(int(time.time())), "user": "{bad"}), token)

    # resolve_request_identity: dev default admin fallback + strict prod rejections
    monkeypatch.setattr(settings, "dev_mode", True)
    monkeypatch.setattr(settings, "admin_telegram_ids", [7770001])
    assert resolve_request_identity(client_host="127.0.0.1", x_dev_user_id=None)[0] == 7770001

    monkeypatch.setattr(settings, "dev_mode", False)
    monkeypatch.setattr(settings, "bot_token", token)
    with pytest.raises(AuthenticationError, match="user|Некорректные"):
        resolve_request_identity(x_telegram_init_data=_sign({"auth_date": str(int(time.time())), "user": "[]"}))
    with pytest.raises(AuthenticationError, match="Telegram ID"):
        resolve_request_identity(
            x_telegram_init_data=_sign({"auth_date": str(int(time.time())), "user": json.dumps({"id": 0})})
        )

    # sync_user_admin_role: promotes admin and demotes revoked admin to client
    user = User(telegram_id=888777666, full_name="Role Sync User", role="client", is_active=True)
    db_session.add(user)
    await db_session.commit()

    monkeypatch.setattr(settings, "admin_telegram_ids", [888777666])
    await sync_user_admin_role(db_session, user, 888777666)
    await db_session.refresh(user)
    assert user.role == "admin"

    monkeypatch.setattr(settings, "admin_telegram_ids", [7770001])
    await sync_user_admin_role(db_session, user, 888777666)
    await db_session.refresh(user)
    assert user.role == "client"


def test_validate_init_data_rejects_non_ascii_hash_without_type_error(monkeypatch):
    from core.config import settings
    from core.exceptions import AuthenticationError
    from core.security import resolve_request_identity, validate_telegram_init_data

    token = "987654321:ValidLookingBotTokenSecret"
    non_ascii_init = f"auth_date={int(time.time())}&hash=%D0%BF%D1%80%D0%B8%D0%B2%D0%B5%D1%82"

    with pytest.raises(ValueError, match="подлинности"):
        validate_telegram_init_data(non_ascii_init, token)

    monkeypatch.setattr(settings, "dev_mode", False)
    monkeypatch.setattr(settings, "bot_token", token)
    with pytest.raises(AuthenticationError) as exc_info:
        resolve_request_identity(x_telegram_init_data=non_ascii_init)
    assert "TypeError" not in str(exc_info.value)
    assert "non-ASCII" not in str(exc_info.value)

