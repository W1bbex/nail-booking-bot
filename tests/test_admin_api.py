from datetime import date, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.app import app


@pytest.mark.asyncio
async def test_admin_block_invalid_time_returns_400_not_500(client: AsyncClient):
    res = await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": "2026-11-05",
            "start_time": "invalid_time",
            "end_time": "14:00",
            "reason": "Тест",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res.status_code == 400
    assert "Некорректный формат" in res.json()["detail"]


@pytest.mark.asyncio
async def test_complete_booking_flow(client: AsyncClient, db_session: AsyncSession):
    target_date = (date.today() + timedelta(days=5)).strftime("%Y-%m-%d")
    res = await client.post(
        "/api/bookings",
        json={
            "master_id": 1,
            "service_id": 2,
            "date": target_date,
            "start_time": "15:00",
            "client_name": "Анастасия",
            "client_phone": "+79998881122",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res.status_code == 200
    booking_id = res.json()["booking_id"]

    await client.post(f"/api/admin/bookings/{booking_id}/confirm", headers={"X-Dev-User-Id": "5568814893"})

    res_complete = await client.post(
        f"/api/admin/bookings/{booking_id}/complete",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_complete.status_code == 200
    assert res_complete.json()["status"] == "completed"


@pytest.mark.asyncio
async def test_unblock_interval_flow(client: AsyncClient):
    target_date = (date.today() + timedelta(days=6)).strftime("%Y-%m-%d")
    res_blk = await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": target_date,
            "start_time": "13:00",
            "end_time": "14:00",
            "reason": "Обед",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_blk.status_code == 200
    block_id = res_blk.json()["id"]

    res_unblk = await client.delete(
        f"/api/admin/block/{block_id}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_unblk.status_code == 200
    assert res_unblk.json()["success"] is True


@pytest.mark.asyncio
async def test_admin_services_catalog_price_and_toggle(client: AsyncClient):
    res_list = await client.get("/api/admin/services", headers={"X-Dev-User-Id": "5568814893"})
    assert res_list.status_code == 200
    services = res_list.json()
    assert len(services) > 0
    target_id = services[0]["id"]
    orig_active = services[0]["is_active"]

    res_price = await client.post(
        f"/api/admin/services/{target_id}/price",
        json={"price": 3500.0},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_price.status_code == 200
    assert res_price.json()["price"] == 3500.0

    res_toggle = await client.post(
        f"/api/admin/services/{target_id}/toggle",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_toggle.status_code == 200
    assert res_toggle.json()["is_active"] != orig_active


@pytest.mark.asyncio
async def test_admin_manual_booking_endpoint(client: AsyncClient):
    target_date = (date.today() + timedelta(days=9)).strftime("%Y-%m-%d")
    res_mb = await client.post(
        "/api/admin/manual-booking",
        json={
            "master_id": 1,
            "service_id": 1,
            "date": target_date,
            "start_time": "12:00",
            "client_name": "Виктория VIP",
            "client_phone": "+79998881122",
            "comment": "Через Mini App CRM",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_mb.status_code == 200
    data = res_mb.json()
    assert data["success"] is True
    assert data["status"] == "confirmed"

    res_sch = await client.get(
        f"/api/admin/schedule?date={target_date}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_sch.status_code == 200
    sch_data = res_sch.json()
    assert "stats" in sch_data
    assert sch_data["stats"]["confirmed"] >= 1
    assert any(b["client_name"] == "Виктория VIP" for b in sch_data["bookings"])


def test_all_api_routes_declare_typed_openapi_response_schemas():
    spec = app.openapi()
    paths = spec["paths"]
    api_paths = [p for p in paths if p.startswith("/api/")]
    assert len(api_paths) >= 20

    missing_schema = []
    for path in api_paths:
        for method, operation in paths[path].items():
            if method.lower() not in {"get", "post", "put", "delete", "patch"}:
                continue
            resp_200 = operation.get("responses", {}).get("200", {})
            schema = resp_200.get("content", {}).get("application/json", {}).get("schema")
            if not schema:
                missing_schema.append(f"{method.upper()} {path}")

    assert missing_schema == [], f"API routes missing typed OpenAPI response schema: {missing_schema}"
