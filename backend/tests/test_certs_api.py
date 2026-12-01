"""RBAC + validation-gating tests for the certificate endpoints.

Auth/RBAC and upload validation run before the handler touches the Postgres-only
``certificates`` table, so these assert the security contract without that table
(mirroring ``test_nginx_api``). The DB round-trip is covered in
``test_certs_service_pg`` (Postgres) and the service is unit-tested elsewhere.
"""

from __future__ import annotations

import pytest
from app.models.audit_log import AuditLog
from app.schemas.tasks import TaskEnqueued
from app.services import tasks as task_service
from httpx import AsyncClient
from sqlalchemy import select

from tests._cert_helpers import generate_key, key_to_pem, make_self_signed

BASE = "/api/v1/certificates"


async def test_list_requires_authentication(db_client: AsyncClient) -> None:
    resp = await db_client.get(BASE)
    assert resp.status_code == 401


# A member may now read the certificate list. That is asserted in
# tests/test_route_authorization.py, which pins the guard on this exact
# route: the request cannot be made here because the SQLite test database
# cannot hold `certificates` (ARRAY and JSONB columns), and the query would
# raise out of the client rather than answering. Writes below stay admin.


async def test_custom_upload_requires_admin(db_client: AsyncClient, member_token: str) -> None:
    resp = await db_client.post(
        f"{BASE}/custom",
        headers={"Authorization": f"Bearer {member_token}"},
        json={"name": "x", "certificate_pem": "a", "private_key_pem": "b"},
    )
    assert resp.status_code == 403


async def test_letsencrypt_request_requires_admin(
    db_client: AsyncClient, member_token: str
) -> None:
    resp = await db_client.post(
        f"{BASE}/letsencrypt",
        headers={"Authorization": f"Bearer {member_token}"},
        json={"name": "x", "domain_names": ["example.com"]},
    )
    assert resp.status_code == 403


async def test_delete_requires_admin(db_client: AsyncClient, member_token: str) -> None:
    resp = await db_client.delete(f"{BASE}/1", headers={"Authorization": f"Bearer {member_token}"})
    assert resp.status_code == 403


async def test_custom_upload_rejects_mismatched_key(
    db_client: AsyncClient, admin_token: str
) -> None:
    cert_pem, _ = make_self_signed(["example.com"])
    wrong_key = key_to_pem(generate_key())
    resp = await db_client.post(
        f"{BASE}/custom",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={
            "name": "mine",
            "certificate_pem": cert_pem,
            "private_key_pem": wrong_key,
        },
    )
    assert resp.status_code == 422
    assert "does not match" in resp.json()["detail"]


async def test_custom_upload_rejects_garbage(db_client: AsyncClient, admin_token: str) -> None:
    resp = await db_client.post(
        f"{BASE}/custom",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"name": "mine", "certificate_pem": "garbage", "private_key_pem": "garbage"},
    )
    assert resp.status_code == 422


# --- DNS-01 credential gating (validated before the certificates table is touched) ---


async def test_dns01_requires_a_credential(db_client: AsyncClient, admin_token: str) -> None:
    resp = await db_client.post(
        f"{BASE}/letsencrypt",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"name": "w", "domain_names": ["*.example.com"], "challenge": "dns-01"},
    )
    assert resp.status_code == 422
    assert "dns_credential_id" in resp.json()["detail"]


async def test_dns01_rejects_unknown_credential(db_client: AsyncClient, admin_token: str) -> None:
    resp = await db_client.post(
        f"{BASE}/letsencrypt",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={
            "name": "w",
            "domain_names": ["*.example.com"],
            "challenge": "dns-01",
            "dns_credential_id": 999999,
        },
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Unknown DNS credential"


async def test_http01_rejects_a_credential(db_client: AsyncClient, admin_token: str) -> None:
    resp = await db_client.post(
        f"{BASE}/letsencrypt",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"name": "w", "domain_names": ["example.com"], "dns_credential_id": 1},
    )
    assert resp.status_code == 422
    assert "dns-01" in resp.json()["detail"]


# --- POST /letsencrypt/test: staging run, no certificate row ------------------------

TEST = f"{BASE}/letsencrypt/test"


@pytest.fixture
def enqueued(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    def fake(**kwargs):
        calls.append(kwargs)
        return TaskEnqueued(task_id="t-1", status="PENDING")

    monkeypatch.setattr(task_service, "enqueue_cert_test", fake)
    return calls


async def test_staging_test_requires_admin(
    db_client: AsyncClient, member_token: str, enqueued
) -> None:
    resp = await db_client.post(
        TEST,
        headers={"Authorization": f"Bearer {member_token}"},
        json={"name": "x", "domain_names": ["example.com"]},
    )
    assert resp.status_code == 403
    assert enqueued == []


async def test_staging_test_enqueues_and_audits_without_a_row(
    db_client: AsyncClient, admin_token: str, session_factory, enqueued
) -> None:
    # SQLite here has no `certificates` table: a 202 proves no row was written.
    resp = await db_client.post(
        TEST,
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"name": "x", "domain_names": ["app.example.com"], "account_email": "ops@example.com"},
    )
    assert resp.status_code == 202, resp.text
    assert resp.json() == {"task_id": "t-1", "task_status": "PENDING"}
    assert enqueued == [
        {
            "domain_names": ["app.example.com"],
            "challenge": "http-01",
            "account_email": "ops@example.com",
            "dns_credential_id": None,
        }
    ]
    async with session_factory() as session:
        rows = list(
            (
                await session.execute(select(AuditLog).where(AuditLog.object_type == "certificate"))
            ).scalars()
        )
    assert len(rows) == 1
    assert rows[0].action == "update"
    assert rows[0].object_id is None
    assert rows[0].meta == {
        "action": "test_staging",
        "domain_names": ["app.example.com"],
        "challenge": "http-01",
        "dns_provider": None,
    }


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({"domain_names": ["*.example.com"], "challenge": "dns-01"}, "dns_credential_id"),
        (
            {"domain_names": ["*.example.com"], "challenge": "dns-01", "dns_credential_id": 999999},
            "Unknown DNS credential",
        ),
        ({"domain_names": ["example.com"], "dns_credential_id": 1}, "dns-01"),
    ],
)
async def test_staging_test_applies_the_dns01_credential_rules(
    db_client: AsyncClient, admin_token: str, enqueued, body: dict, detail: str
) -> None:
    resp = await db_client.post(
        TEST, headers={"Authorization": f"Bearer {admin_token}"}, json={"name": "w", **body}
    )
    assert resp.status_code == 422
    assert detail in resp.json()["detail"]
    assert enqueued == []
