"""The staging test task: one issuance on Let's Encrypt staging, discarded.

The issuer is injected (no network) and the session factory is the in-memory
SQLite one from conftest, the pattern of test_certs_issuance.py.
"""

from __future__ import annotations

import pytest
from app.core.config import settings
from app.services import tasks as task_service
from app.services.certs import dns_credentials
from app.services.certs.acme_client import (
    AcmeIssuanceError,
    DnsProviderNotConfigured,
    SelfSignedIssuer,
)
from app.tasks import certs as cert_tasks


class _RefusingIssuer:
    def issue(self, domain_names):
        raise AcmeIssuanceError("app.example.com: 203.0.113.10: Invalid response: 404")


async def test_a_passing_test_reports_ok_and_writes_nothing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "nginx_certs_dir", str(tmp_path))
    result = await cert_tasks._test_issue_async(
        ["app.example.com"], "http-01", None, None, issuer=SelfSignedIssuer()
    )
    assert result == {
        "ok": True,
        "simulated": False,
        "challenge": "http-01",
        "domain_names": ["app.example.com"],
        "error": None,
    }
    assert list(tmp_path.iterdir()) == []


async def test_a_failing_test_reports_lets_encrypts_message() -> None:
    result = await cert_tasks._test_issue_async(
        ["app.example.com"], "http-01", None, None, issuer=_RefusingIssuer()
    )
    assert result["ok"] is False
    assert result["error"] == "app.example.com: 203.0.113.10: Invalid response: 404"


async def test_self_signed_mode_simulates_without_contacting_anyone(monkeypatch) -> None:
    monkeypatch.setattr(settings, "acme_self_signed", True)
    result = await cert_tasks._test_issue_async(["app.example.com"], "dns-01", None, 7)
    assert result["ok"] is True
    assert result["simulated"] is True
    assert result["challenge"] == "dns-01"


async def test_a_dns01_test_with_a_missing_credential_fails_cleanly(session_factory) -> None:
    result = await cert_tasks._test_issue_async(
        ["*.example.com"], "dns-01", None, 999, session_factory=session_factory
    )
    assert result["ok"] is False
    assert "999 no longer exists" in result["error"]


async def test_the_staging_directory_is_the_one_used(monkeypatch) -> None:
    seen: dict = {}

    def fake_builder(**kwargs):
        seen.update(kwargs)
        return SelfSignedIssuer()

    monkeypatch.setattr(cert_tasks, "build_acme_issuer", fake_builder)
    monkeypatch.setattr(settings, "acme_staging_directory_url", "https://staging.test/dir")
    result = await cert_tasks._test_issue_async(["app.example.com"], "http-01", "me@x.test", None)
    assert result["ok"] is True
    assert seen == {
        "directory_url": "https://staging.test/dir",
        "account_email": "me@x.test",
        "challenge_type": "http-01",
        "dns_provider": None,
    }


async def test_build_provider_by_id_refuses_none_and_unknown(session_factory) -> None:
    async with session_factory() as session:
        with pytest.raises(DnsProviderNotConfigured):
            await dns_credentials.build_provider_by_id(session, None)
        with pytest.raises(DnsProviderNotConfigured, match="no longer exists"):
            await dns_credentials.build_provider_by_id(session, 999)


def test_enqueue_runs_the_task_and_its_result_is_readable(monkeypatch) -> None:
    # Celery runs eagerly in tests (conftest); self-signed mode keeps it offline.
    monkeypatch.setattr(settings, "acme_self_signed", True)
    enqueued = task_service.enqueue_cert_test(
        domain_names=["app.example.com"],
        challenge="http-01",
        account_email=None,
        dns_credential_id=None,
    )
    status = task_service.get_task_status(enqueued.task_id)
    assert status.ready is True
    assert status.result["simulated"] is True
