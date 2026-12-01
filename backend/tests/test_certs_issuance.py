"""Issuance orchestration against a certificate row (no DB, no network).

Uses the real :class:`SelfSignedIssuer` so the full issue -> store -> record
path is exercised with genuine certificate parsing, plus a failing issuer to
prove the error path records ``status=failed`` and re-raises.
"""

from __future__ import annotations

import pytest
from app.models.certificate import Certificate
from app.models.enums import CertificateProvider, CertificateStatus
from app.services.certs import storage
from app.services.certs.acme_client import IssuedCertificate, SelfSignedIssuer
from app.services.certs.issuance import issue_for_certificate


def _pending_cert(cert_id: int = 5) -> Certificate:
    cert = Certificate(
        name="test",
        provider=CertificateProvider.letsencrypt,
        status=CertificateStatus.pending,
        domain_names=["example.com"],
        meta={},
    )
    cert.id = cert_id
    return cert


class _FailingIssuer:
    def issue(self, domain_names: list[str]) -> IssuedCertificate:
        raise RuntimeError("ACME order failed: DNS lookup error")


def test_successful_issuance_updates_row_and_writes_material(tmp_path) -> None:
    cert = _pending_cert()
    issue_for_certificate(cert, issuer=SelfSignedIssuer(), certs_dir=str(tmp_path))

    assert cert.status == CertificateStatus.active
    assert cert.expires_on is not None
    assert cert.domain_names == ["example.com"]
    assert cert.meta["last_error"] is None
    assert storage.material_exists(str(tmp_path), cert.id)


def test_domains_refreshed_from_issued_leaf(tmp_path) -> None:
    cert = _pending_cert()
    cert.domain_names = ["multi.example.com", "alt.example.com"]
    issue_for_certificate(cert, issuer=SelfSignedIssuer(), certs_dir=str(tmp_path))
    assert cert.domain_names == ["multi.example.com", "alt.example.com"]


def test_failed_issuance_records_error_and_reraises(tmp_path) -> None:
    cert = _pending_cert()
    with pytest.raises(RuntimeError, match="ACME order failed"):
        issue_for_certificate(cert, issuer=_FailingIssuer(), certs_dir=str(tmp_path))

    assert cert.status == CertificateStatus.failed
    assert "ACME order failed" in cert.meta["last_error"]
    assert not storage.material_exists(str(tmp_path), cert.id)


def test_issuance_requires_persisted_id(tmp_path) -> None:
    cert = _pending_cert()
    cert.id = None
    with pytest.raises(ValueError, match="have an id"):
        issue_for_certificate(cert, issuer=SelfSignedIssuer(), certs_dir=str(tmp_path))


# --- DNS-01 propagation hook ----------------------------------------------------

from app.services.certs.acme_client import AcmeIssuer, ChallengeType  # noqa: E402
from app.services.certs.issuance import build_issuer  # noqa: E402


class _RecordingProvider:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def set_txt_record(self, name: str, value: str) -> None:
        self.log.append(f"set:{name}={value}")

    def remove_txt_record(self, name: str, value: str) -> None:
        self.log.append(f"remove:{name}={value}")


class _Chall:
    @staticmethod
    def validation_domain_name(domain: str) -> str:
        return f"_acme-challenge.{domain}"


class _Challb:
    chall = _Chall()


def _dns_issuer(tmp_path, provider, check) -> AcmeIssuer:
    return AcmeIssuer(
        directory_url="https://acme.invalid/directory",
        account_email=None,
        http_challenge_dir=str(tmp_path),
        read_account_key=lambda: None,
        write_account_key=lambda pem: None,
        challenge_type=ChallengeType.DNS_01,
        dns_provider=provider,
        propagation_check=check,
    )


def test_dns01_provisioning_sets_record_then_waits_for_propagation(tmp_path) -> None:
    log: list[str] = []
    issuer = _dns_issuer(
        tmp_path, _RecordingProvider(log), lambda n, v: log.append(f"check:{n}={v}")
    )
    cleanups: list = []

    issuer._provision_challenge(_Challb(), "example.com", "tok", cleanups)

    assert log == ["set:_acme-challenge.example.com=tok", "check:_acme-challenge.example.com=tok"]
    assert cleanups == [("_acme-challenge.example.com", "tok")]
    issuer._cleanup_challenges(cleanups)
    assert log[-1] == "remove:_acme-challenge.example.com=tok"


def test_dns01_propagation_failure_propagates_but_keeps_cleanup_entry(tmp_path) -> None:
    log: list[str] = []

    def failing_check(name: str, value: str) -> None:
        raise RuntimeError("not propagated")

    issuer = _dns_issuer(tmp_path, _RecordingProvider(log), failing_check)
    cleanups: list = []
    with pytest.raises(RuntimeError, match="not propagated"):
        issuer._provision_challenge(_Challb(), "example.com", "tok", cleanups)
    # issue() runs _cleanup_challenges in a finally block, so the entry must exist.
    assert cleanups == [("_acme-challenge.example.com", "tok")]


def test_build_issuer_wires_propagation_check_only_for_dns01() -> None:
    dns_cert = _pending_cert()
    dns_cert.meta = {"challenge": "dns-01"}
    http_cert = _pending_cert()
    http_cert.meta = {"challenge": "http-01"}

    assert build_issuer(dns_cert)._propagation_check is not None
    assert build_issuer(http_cert)._propagation_check is None


def test_the_propagation_check_follows_the_configured_mode(monkeypatch) -> None:
    """The DNS-01 check reads its mode and DoH resolvers from settings.

    `auto` is the default: it finds the zone's nameservers over DoH and only
    falls back to DoH for the TXT check itself when port 53 is blocked — the
    network a split-horizon domain controller and a firewalled port 53 make.
    """
    from app.core.config import settings

    monkeypatch.setattr(settings, "acme_dns_propagation_mode", "doh")
    monkeypatch.setattr(settings, "acme_doh_urls", "https://doh.example/dns-query")
    cert = _pending_cert()
    cert.meta = {"challenge": "dns-01"}

    check = build_issuer(cert)._propagation_check

    assert check.keywords["mode"] == "doh"
    assert check.keywords["doh_urls"] == ["https://doh.example/dns-query"]


def test_auto_is_the_default_propagation_mode() -> None:
    from app.core.config import Settings

    assert Settings().acme_dns_propagation_mode == "auto"


def _acme_issuer_no_store() -> AcmeIssuer:
    return AcmeIssuer(
        directory_url="https://acme.test/directory",
        account_email="ops@example.com",
        http_challenge_dir="/tmp/unused",
        read_account_key=lambda: None,
        write_account_key=lambda pem: None,
    )


def _stub_directory(monkeypatch) -> None:
    from acme import client, messages

    directory = messages.Directory.from_json({"newAccount": "https://acme.test/new-acct"})
    monkeypatch.setattr(
        client.ClientV2, "get_directory", classmethod(lambda cls, url, net: directory)
    )


def test_new_client_reuses_existing_account_url_on_conflict(monkeypatch) -> None:
    """Regression: with a persisted account key the ACME server answers newAccount
    with 200 + Location, which acme-python raises as ``ConflictError``. Swallowing
    it left ``net.account`` unset, so every later request had no ``kid`` and the
    second issuance (and every renewal) failed with
    "Unable to validate JWS :: No Key ID in JWS header"."""
    import josepy as jose
    from acme import client, errors
    from app.services.certs.acme_client import _generate_key

    _stub_directory(monkeypatch)

    def conflict(self, new_account):
        raise errors.ConflictError("https://acme.test/acct/42")

    monkeypatch.setattr(client.ClientV2, "new_account", conflict)

    acme_client = _acme_issuer_no_store()._new_client(jose.JWKRSA(key=_generate_key()))

    assert acme_client.net.account is not None
    assert acme_client.net.account["uri"] == "https://acme.test/acct/42"


def test_new_client_surfaces_registration_errors(monkeypatch) -> None:
    """Anything other than "account already exists" must not be hidden."""
    import josepy as jose
    from acme import client, errors
    from app.services.certs.acme_client import _generate_key

    _stub_directory(monkeypatch)

    def rejected(self, new_account):
        raise errors.Error("invalid contact")

    monkeypatch.setattr(client.ClientV2, "new_account", rejected)

    with pytest.raises(errors.Error, match="invalid contact"):
        _acme_issuer_no_store()._new_client(jose.JWKRSA(key=_generate_key()))


# --- build_acme_issuer: the account key follows the directory -----------------------

from app.core.config import settings  # noqa: E402
from app.services.certs.issuance import build_acme_issuer  # noqa: E402


def test_build_acme_issuer_stores_the_account_key_under_its_directory(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "nginx_certs_dir", str(tmp_path))
    issuer = build_acme_issuer(
        directory_url="https://staging.test/directory",
        account_email="ops@example.com",
        challenge_type=ChallengeType.HTTP_01,
    )
    issuer._write_account_key("STAGING-KEY")

    assert issuer._directory_url == "https://staging.test/directory"
    assert issuer._account_email == "ops@example.com"
    assert issuer._read_account_key() == "STAGING-KEY"
    assert (
        storage.read_account_key(
            str(tmp_path), "https://staging.test/directory", settings.acme_account_email
        )
        == "STAGING-KEY"
    )
    assert (
        storage.read_account_key(
            str(tmp_path), settings.acme_directory_url, settings.acme_account_email
        )
        is None
    )


def test_build_acme_issuer_wires_propagation_only_for_dns01() -> None:
    dns = build_acme_issuer(
        directory_url="https://staging.test/directory",
        account_email=None,
        challenge_type=ChallengeType.DNS_01,
    )
    http = build_acme_issuer(
        directory_url="https://staging.test/directory",
        account_email=None,
        challenge_type=ChallengeType.HTTP_01,
    )
    assert dns._propagation_check is not None
    assert http._propagation_check is None


def test_build_issuer_keys_the_account_by_the_meta_directory(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "nginx_certs_dir", str(tmp_path))
    cert = _pending_cert()
    cert.meta = {"challenge": "http-01", "directory_url": "https://other.test/directory"}

    issuer = build_issuer(cert)
    issuer._write_account_key("OTHER-KEY")

    assert issuer._directory_url == "https://other.test/directory"
    assert (
        storage.read_account_key(
            str(tmp_path), "https://other.test/directory", settings.acme_account_email
        )
        == "OTHER-KEY"
    )


# --- what Let's Encrypt said, and HTTP-01 token cleanup -------------------------------

from types import SimpleNamespace  # noqa: E402

from app.services.certs.acme_client import AcmeIssuanceError  # noqa: E402


def _failed_authzr(domain: str, detail: str):
    from acme import challenges, messages

    challb = messages.ChallengeBody(
        chall=challenges.HTTP01(token=b"t" * 32),
        status=messages.STATUS_INVALID,
        error=messages.Error(typ="urn:ietf:params:acme:error:unauthorized", detail=detail),
    )
    body = messages.Authorization(
        identifier=messages.Identifier(typ=messages.IDENTIFIER_FQDN, value=domain),
        challenges=[challb],
        status=messages.STATUS_INVALID,
    )
    return messages.AuthorizationResource(body=body, uri=f"https://acme.test/authz/{domain}")


class _HttpChallb:
    def __init__(self, seed: bytes) -> None:
        from acme import challenges

        self.chall = challenges.HTTP01(token=seed * 32)

    def response_and_validation(self, account_jwk):
        return self.chall.response_and_validation(account_jwk)


class _FakeAcmeClient:
    """Order with one authorization per domain; records the token files seen at answer time."""

    def __init__(self, domains: list[str], finalize, challenge_dir) -> None:
        self.order = SimpleNamespace(
            authorizations=[
                SimpleNamespace(
                    body=SimpleNamespace(
                        identifier=SimpleNamespace(value=d),
                        challenges=[_HttpChallb(bytes([65 + i]))],
                    )
                )
                for i, d in enumerate(domains)
            ]
        )
        self._finalize = finalize
        self.dir = challenge_dir
        self.seen: list[str] = []

    def new_order(self, csr_pem):
        return self.order

    def answer_challenge(self, challb, response):
        token = challb.chall.encode("token")
        assert (self.dir / token).is_file()
        self.seen.append(token)

    def poll_and_finalize(self, order):
        return self._finalize()


def _http_issuer(tmp_path, monkeypatch, fake: _FakeAcmeClient) -> AcmeIssuer:
    issuer = AcmeIssuer(
        directory_url="https://acme.test/directory",
        account_email=None,
        http_challenge_dir=str(tmp_path),
        read_account_key=lambda: None,
        write_account_key=lambda pem: None,
    )
    monkeypatch.setattr(issuer, "_new_client", lambda jwk: fake)
    return issuer


def test_a_failed_validation_reads_lets_encrypts_detail_per_domain(tmp_path, monkeypatch) -> None:
    from acme import errors

    def refuse():
        raise errors.ValidationError(
            [
                _failed_authzr(
                    "app.example.com",
                    "203.0.113.10: Invalid response from http://app.example.com/x: 404",
                ),
                _failed_authzr(
                    "www.example.com", "DNS problem: NXDOMAIN looking up A for www.example.com"
                ),
            ]
        )

    fake = _FakeAcmeClient(["app.example.com", "www.example.com"], refuse, tmp_path)
    with pytest.raises(AcmeIssuanceError) as caught:
        _http_issuer(tmp_path, monkeypatch, fake).issue(["app.example.com", "www.example.com"])

    assert str(caught.value).splitlines() == [
        "app.example.com: 203.0.113.10: Invalid response from http://app.example.com/x: 404",
        "www.example.com: DNS problem: NXDOMAIN looking up A for www.example.com",
    ]


def test_an_error_without_text_is_named_by_its_class(tmp_path, monkeypatch) -> None:
    class Silent(Exception):
        pass

    def silent():
        raise Silent()

    fake = _FakeAcmeClient(["app.example.com"], silent, tmp_path)
    with pytest.raises(AcmeIssuanceError, match="^Silent$"):
        _http_issuer(tmp_path, monkeypatch, fake).issue(["app.example.com"])


def test_http01_tokens_are_removed_after_success(tmp_path, monkeypatch) -> None:
    pem = SelfSignedIssuer().issue(["app.example.com"]).fullchain_pem
    fake = _FakeAcmeClient(
        ["app.example.com"], lambda: SimpleNamespace(fullchain_pem=pem), tmp_path
    )

    _http_issuer(tmp_path, monkeypatch, fake).issue(["app.example.com"])

    assert len(fake.seen) == 1  # the token existed while the challenge was answered
    assert list(tmp_path.iterdir()) == []


def test_http01_tokens_are_removed_after_failure(tmp_path, monkeypatch) -> None:
    def boom():
        raise RuntimeError("order failed")

    fake = _FakeAcmeClient(["app.example.com", "www.example.com"], boom, tmp_path)
    with pytest.raises(RuntimeError, match="order failed") as caught:
        _http_issuer(tmp_path, monkeypatch, fake).issue(["app.example.com", "www.example.com"])

    assert type(caught.value) is RuntimeError
    assert len(fake.seen) == 2
    assert list(tmp_path.iterdir()) == []
