from __future__ import annotations

import itertools
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

import video_scribe.config as config_module
import video_scribe.privacy.governance as governance_module
from video_scribe.config import (
    PrivacyConfig,
    PrivacyProxyTrustConfig,
    merge_privacy_configs,
    tighten_with_org_policy,
)
from video_scribe.privacy.gateway import PrivacyGateway
from video_scribe.privacy.governance import OrgPolicySource, OrgPolicyStatus
from video_scribe.privacy.models import PrivacyGatewayError, PrivacyPolicyError
from video_scribe.privacy.pseudonymizer import _scan_text_anomalies
from video_scribe.schemas.privacy import (
    DestinationTrustClass,
    PrivacyDecision,
    PrivacyMode,
    ReasonCode,
)
from video_scribe.state.store import JobStore


@pytest.fixture(autouse=True)
def _isolate_org_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        config_module, "org_policy_readonly_path", lambda: tmp_path / "absent.yaml"
    )
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH", raising=False)
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", raising=False)


def _gateway(tmp_path: Path, config: PrivacyConfig | None = None, **kwargs: Any) -> PrivacyGateway:
    store = JobStore(tmp_path / "job")
    return PrivacyGateway(store=store, config=config, **kwargs)


def _corporate(**overrides: Any) -> PrivacyProxyTrustConfig:
    data: dict[str, Any] = {
        "mode": "corporate_explicit",
        "proxy_url": "https://proxy.example.com:8443",
        "allowed_proxy_hosts": ["proxy.example.com"],
    }
    data.update(overrides)
    return PrivacyProxyTrustConfig(**data)


def _cloud() -> SimpleNamespace:
    return SimpleNamespace(trust_class=DestinationTrustClass.APPROVED_CLOUD)


def _resolve(
    gateway: PrivacyGateway, addresses: list[str] | None = None
) -> Any:
    gateway.dns_resolver = lambda host, port: addresses or ["8.8.8.8"]  # type: ignore[assignment]
    return gateway._resolve_proxy_spec(_cloud())


# --------------------------------------------------------------- config schema


def test_proxy_defaults_are_direct_only() -> None:
    proxy = PrivacyConfig().proxy
    assert proxy.mode == "direct_only"
    assert proxy.proxy_url is None
    assert proxy.trust_env is False
    assert proxy.require_tls_proxy is True
    assert proxy.allowed_proxy_hosts == []


def test_proxy_url_is_canonicalized() -> None:
    proxy = _corporate(proxy_url="HTTPS://Proxy.Example.COM:8443/")
    assert proxy.proxy_url == "https://proxy.example.com:8443"


def test_proxy_url_ipv6_keeps_brackets() -> None:
    proxy = _corporate(
        proxy_url="https://[2001:DB8::1]:3128",
        allowed_proxy_hosts=["2001:db8::1"],
    )
    assert proxy.proxy_url == "https://[2001:db8::1]:3128"
    assert proxy.allowed_proxy_hosts == ["2001:db8::1"]


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pass@proxy.example.com",
        "https://proxy.example.com/path",
        "https://proxy.example.com/?q=1",
        "https://proxy.example.com/#frag",
        "ftp://proxy.example.com",
    ],
)
def test_proxy_url_rejects_unsafe_forms(url: str) -> None:
    with pytest.raises(ValidationError):
        _corporate(proxy_url=url)


def test_direct_only_rejects_proxy_url() -> None:
    with pytest.raises(ValidationError):
        PrivacyProxyTrustConfig(mode="direct_only", proxy_url="https://proxy.example.com")


def test_locked_empty_hosts_cannot_carry_hosts() -> None:
    with pytest.raises(ValidationError):
        PrivacyProxyTrustConfig(
            mode="corporate_explicit",
            proxy_hosts_locked_empty=True,
            allowed_proxy_hosts=["proxy.example.com"],
        )


def test_allowed_hosts_are_deduplicated_and_sorted() -> None:
    proxy = _corporate(
        allowed_proxy_hosts=["proxy.example.com", "a.example.com", "proxy.example.com"]
    )
    assert proxy.allowed_proxy_hosts == ["a.example.com", "proxy.example.com"]


def test_non_canonical_allowed_host_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _corporate(allowed_proxy_hosts=["Proxy.Example.com"])


# --------------------------------------------------------------- merge matrix


def test_default_layer_does_not_claim_proxy() -> None:
    merged = merge_privacy_configs([PrivacyConfig(), PrivacyConfig(proxy=_corporate())])
    assert merged.proxy.mode == "corporate_explicit"


def test_direct_only_layer_clears_corporate_topology() -> None:
    merged = merge_privacy_configs(
        [
            PrivacyConfig(proxy=_corporate()),
            PrivacyConfig(proxy=PrivacyProxyTrustConfig(mode="direct_only")),
        ]
    )
    assert merged.proxy.mode == "direct_only"
    assert merged.proxy.proxy_url is None
    assert merged.proxy.allowed_proxy_hosts == []
    assert merged.proxy.require_tls_proxy is True


def test_corporate_hosts_intersect() -> None:
    merged = merge_privacy_configs(
        [
            PrivacyConfig(
                proxy=_corporate(
                    proxy_url="https://a.example.com",
                    allowed_proxy_hosts=["a.example.com", "shared.example.com"],
                )
            ),
            PrivacyConfig(
                proxy=_corporate(
                    proxy_url="https://b.example.com",
                    allowed_proxy_hosts=["b.example.com", "shared.example.com"],
                )
            ),
        ]
    )
    assert merged.proxy.allowed_proxy_hosts == ["shared.example.com"]
    assert merged.proxy.proxy_hosts_locked_empty is False


def test_empty_host_list_intersection_is_sticky() -> None:
    merged = merge_privacy_configs(
        [
            PrivacyConfig(proxy=_corporate()),
            PrivacyConfig(
                proxy=PrivacyProxyTrustConfig(
                    mode="corporate_explicit", proxy_hosts_locked_empty=True
                )
            ),
        ]
    )
    assert merged.proxy.allowed_proxy_hosts == []
    assert merged.proxy.proxy_hosts_locked_empty is True


def test_merge_is_idempotent() -> None:
    layers = [
        PrivacyConfig(proxy=_corporate(require_tls_proxy=False)),
        PrivacyConfig(
            proxy=_corporate(allowed_proxy_hosts=["proxy.example.com", "extra.example"])
        ),
    ]
    once = merge_privacy_configs(layers)
    twice = merge_privacy_configs([once, *layers])
    assert once.proxy.model_dump() == twice.proxy.model_dump()


# ------------------------------------------------------------- tighten matrix


def test_locked_direct_only_forces_direct_shape() -> None:
    effective = PrivacyConfig(proxy=_corporate(allow_loopback_http_proxy=True))
    locked = PrivacyConfig(proxy=PrivacyProxyTrustConfig(mode="direct_only"))
    tightened = tighten_with_org_policy(effective, locked)
    assert tightened.proxy.mode == "direct_only"
    assert tightened.proxy.proxy_url is None
    assert tightened.proxy.allowed_proxy_hosts == []
    assert tightened.proxy.allow_loopback_http_proxy is False


def test_locked_corporate_intersects_hosts_and_tightens_flags() -> None:
    effective = PrivacyConfig(
        proxy=_corporate(
            require_tls_proxy=False,
            allow_loopback_http_proxy=True,
            allowed_proxy_hosts=["proxy.example.com", "effective.example"],
        )
    )
    locked = PrivacyConfig(proxy=_corporate(require_tls_proxy=True))
    tightened = tighten_with_org_policy(effective, locked)
    assert tightened.proxy.allowed_proxy_hosts == ["proxy.example.com"]
    assert tightened.proxy.require_tls_proxy is True
    assert tightened.proxy.allow_loopback_http_proxy is False


def test_tighten_is_idempotent_across_matrix() -> None:
    effectives = [
        PrivacyConfig(),
        PrivacyConfig(proxy=PrivacyProxyTrustConfig(mode="direct_only")),
        PrivacyConfig(proxy=_corporate()),
        PrivacyConfig(
            proxy=_corporate(
                proxy_url="https://other.example.com",
                allowed_proxy_hosts=["other.example.com", "proxy.example.com"],
                require_tls_proxy=False,
                allow_loopback_http_proxy=True,
            )
        ),
    ]
    lockeds = [
        PrivacyConfig(),
        PrivacyConfig(proxy=PrivacyProxyTrustConfig(mode="direct_only")),
        PrivacyConfig(proxy=_corporate()),
        PrivacyConfig(
            proxy=_corporate(
                proxy_url="https://locked.example.com",
                allowed_proxy_hosts=["locked.example.com", "proxy.example.com"],
            )
        ),
    ]
    for effective, locked in itertools.product(effectives, lockeds):
        once = tighten_with_org_policy(effective, locked)
        twice = tighten_with_org_policy(once, locked)
        assert once.model_dump(mode="json") == twice.model_dump(mode="json")


# --------------------------------------------------------------- proxy specs


def test_direct_only_returns_no_proxy(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    assert _resolve(gateway) is None


def test_local_trust_class_always_direct(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path, config=PrivacyConfig(proxy=_corporate()))
    destination = SimpleNamespace(trust_class=DestinationTrustClass.LOCAL_TRUSTED_RUNTIME)
    assert gateway._resolve_proxy_spec(destination) is None


def test_locked_empty_hosts_block_egress(tmp_path: Path) -> None:
    config = PrivacyConfig(
        proxy=PrivacyProxyTrustConfig(
            mode="corporate_explicit", proxy_hosts_locked_empty=True
        )
    )
    gateway = _gateway(tmp_path, config=config)
    with pytest.raises(PrivacyGatewayError) as excinfo:
        _resolve(gateway)
    assert ReasonCode.NETWORK_POLICY_VIOLATION in excinfo.value.reason_codes


def test_unlisted_proxy_host_blocks_egress(tmp_path: Path) -> None:
    gateway = _gateway(
        tmp_path,
        config=PrivacyConfig(proxy=_corporate(allowed_proxy_hosts=["other.example"])),
    )
    with pytest.raises(PrivacyGatewayError) as excinfo:
        _resolve(gateway)
    assert ReasonCode.NETWORK_POLICY_VIOLATION in excinfo.value.reason_codes


def test_https_proxy_loopback_requires_exception(tmp_path: Path) -> None:
    gateway = _gateway(
        tmp_path,
        config=PrivacyConfig(
            proxy=_corporate(
                proxy_url="https://127.0.0.1:8443",
                allowed_proxy_hosts=["127.0.0.1"],
            )
        ),
    )
    with pytest.raises(PrivacyGatewayError):
        _resolve(gateway, ["127.0.0.1"])


def test_https_proxy_loopback_allowed_with_exception(tmp_path: Path) -> None:
    gateway = _gateway(
        tmp_path,
        config=PrivacyConfig(
            proxy=_corporate(
                proxy_url="https://127.0.0.1:8443",
                allowed_proxy_hosts=["127.0.0.1"],
                allow_loopback_http_proxy=True,
            )
        ),
    )
    spec = _resolve(gateway, ["127.0.0.1"])
    assert spec is not None
    assert spec.proxy_url == "https://127.0.0.1:8443"


def test_http_proxy_requires_tls_opt_out(tmp_path: Path) -> None:
    gateway = _gateway(
        tmp_path,
        config=PrivacyConfig(
            proxy=_corporate(
                proxy_url="http://127.0.0.1:3128",
                allowed_proxy_hosts=["127.0.0.1"],
                allow_loopback_http_proxy=True,
            )
        ),
    )
    with pytest.raises(PrivacyGatewayError):
        _resolve(gateway, ["127.0.0.1"])


def test_http_loopback_proxy_allowed_when_explicit(tmp_path: Path) -> None:
    gateway = _gateway(
        tmp_path,
        config=PrivacyConfig(
            proxy=_corporate(
                proxy_url="http://127.0.0.1:3128",
                allowed_proxy_hosts=["127.0.0.1"],
                allow_loopback_http_proxy=True,
                require_tls_proxy=False,
            )
        ),
    )
    spec = _resolve(gateway, ["127.0.0.1"])
    assert spec is not None
    assert spec.proxy_url == "http://127.0.0.1:3128"


def test_public_https_proxy_is_accepted(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path, config=PrivacyConfig(proxy=_corporate()))
    spec = _resolve(gateway, ["8.8.8.8"])
    assert spec is not None
    assert spec.ssl_context is None


def test_invalid_ca_bundle_blocks_egress(tmp_path: Path) -> None:
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("not a certificate", encoding="utf-8")
    gateway = _gateway(
        tmp_path,
        config=PrivacyConfig(proxy=_corporate(ca_bundle_path=str(ca_file))),
    )
    with pytest.raises(PrivacyGatewayError):
        _resolve(gateway)


def test_valid_pem_ca_bundle_loads_via_cadata(tmp_path: Path) -> None:
    import certifi

    src_pem = Path(certifi.where()).read_text(encoding="utf-8")
    ca_file = tmp_path / "valid_ca.pem"
    ca_file.write_text(src_pem, encoding="utf-8")
    gateway = _gateway(
        tmp_path,
        config=PrivacyConfig(proxy=_corporate(ca_bundle_path=str(ca_file))),
    )
    spec = _resolve(gateway, ["8.8.8.8"])
    assert spec is not None
    assert spec.ssl_context is not None
    assert spec.ssl_context.cert_store_stats()["x509_ca"] >= 1


def test_non_ascii_utf8_ca_bundle_raises_gateway_error(tmp_path: Path) -> None:
    ca_file = tmp_path / "non_ascii_ca.pem"
    ca_file.write_text("证书不是有效的PEM", encoding="utf-8")
    gateway = _gateway(
        tmp_path,
        config=PrivacyConfig(proxy=_corporate(ca_bundle_path=str(ca_file))),
    )
    with pytest.raises(PrivacyGatewayError):
        _resolve(gateway)


def test_missing_ca_bundle_blocks_egress(tmp_path: Path) -> None:
    gateway = _gateway(
        tmp_path,
        config=PrivacyConfig(
            proxy=_corporate(ca_bundle_path=str(tmp_path / "missing.pem"))
        ),
    )
    with pytest.raises(PrivacyGatewayError):
        _resolve(gateway)


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unsupported")
def test_symlinked_ca_bundle_blocks_egress(tmp_path: Path) -> None:
    real = tmp_path / "real.pem"
    real.write_text("not a certificate", encoding="utf-8")
    link = tmp_path / "ca.pem"
    try:
        os.symlink(real, link)
    except (OSError, NotImplementedError) as exc:
        if (
            sys.platform == "win32"
            and os.environ.get("VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS") == "1"
        ):
            pytest.fail(
                "H-T11 requires Windows symlink privilege when "
                f"VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS=1: {exc}"
            )
        pytest.skip("symlink creation not permitted")
    gateway = _gateway(
        tmp_path,
        config=PrivacyConfig(proxy=_corporate(ca_bundle_path=str(link))),
    )
    with pytest.raises(PrivacyGatewayError):
        _resolve(gateway)


def test_transport_pools_are_lazy_and_owned(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path, config=PrivacyConfig(proxy=_corporate()))
    assert gateway._direct_sync_transport is None
    direct = gateway._transport_for_spec(None)
    assert gateway._transport_for_spec(None) is direct
    spec = _resolve(gateway, ["8.8.8.8"])
    proxied = gateway._transport_for_spec(spec)
    assert gateway._transport_for_spec(spec) is proxied
    gateway.close()
    assert gateway._direct_sync_transport is None
    assert gateway._proxy_sync_transports == {}


def test_injected_transport_wins_over_pool(tmp_path: Path) -> None:
    import httpx

    inner = httpx.MockTransport(lambda request: httpx.Response(200))
    gateway = _gateway(
        tmp_path,
        config=PrivacyConfig(proxy=_corporate()),
        inner_transport=inner,
    )
    assert gateway._transport_for_spec(None) is inner


# ------------------------------------------------------------ runtime verify


def _status(**overrides: Any) -> OrgPolicyStatus:
    data: dict[str, Any] = {
        "source": OrgPolicySource.NONE,
        "locked": True,
        "locked_failure": False,
    }
    data.update(overrides)
    return OrgPolicyStatus(**data)


def test_runtime_locked_failure_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _gateway(tmp_path)
    monkeypatch.setattr(
        governance_module,
        "verify_runtime_org_policy",
        lambda effective, **kwargs: _status(
            locked_failure=True, error_code="unreadable_or_corrupt"
        ),
    )
    with pytest.raises(PrivacyPolicyError) as excinfo:
        gateway._verify_org_policy()
    assert ReasonCode.OFFLINE_MODE in excinfo.value.reason_codes
    assert ReasonCode.STALE_POLICY in excinfo.value.reason_codes


def test_runtime_mismatch_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = _gateway(tmp_path)
    monkeypatch.setattr(
        governance_module,
        "verify_runtime_org_policy",
        lambda effective, **kwargs: _status(error_code="runtime_policy_mismatch"),
    )
    with pytest.raises(PrivacyPolicyError) as excinfo:
        gateway._verify_org_policy()
    assert ReasonCode.STALE_POLICY in excinfo.value.reason_codes


def test_runtime_ok_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = _gateway(tmp_path)
    monkeypatch.setattr(
        governance_module,
        "verify_runtime_org_policy",
        lambda effective, **kwargs: _status(source=OrgPolicySource.NONE, locked=False),
    )
    gateway._verify_org_policy()


def test_issue_approval_verifies_org_policy_first(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    sentinel = RuntimeError("verify-first")

    def _boom() -> None:
        raise sentinel

    gateway._verify_org_policy = _boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError) as excinfo:
        gateway.issue_approval(None, None, None)  # type: ignore[arg-type]
    assert excinfo.value is sentinel


def test_probe_verifies_org_policy_first(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    sentinel = RuntimeError("verify-first")

    def _boom() -> None:
        raise sentinel

    gateway._verify_org_policy = _boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError) as excinfo:
        gateway.probe("https://example.com/v1/models")
    assert excinfo.value is sentinel


# ------------------------------------------------------- P3 P2 hardening


def test_escape_anomaly_detected_after_normalization() -> None:
    _, _, malformed_escapes = _scan_text_anomalies("［［VS_ESC:ESC］］")
    assert malformed_escapes


def test_valid_escape_is_not_malformed() -> None:
    _, _, malformed_escapes = _scan_text_anomalies("[[VS_ESC:ESC]]")
    assert malformed_escapes == []


def test_uppercase_docx_member_is_read(tmp_path: Path) -> None:
    import zipfile

    from video_scribe.privacy.adapters.base import InspectionContext
    from video_scribe.privacy.adapters.docx import inspect_docx
    from video_scribe.privacy.policy import PrivacyPolicyEngine
    from video_scribe.schemas.privacy import SourceClassification

    path = tmp_path / "upper.docx"
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/Word/Document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.'
        'wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/officeDocument" Target="Word/Document.xml"/>'
        "</Relationships>"
    )
    document = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Uppercase body</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("Word/Document.xml", document)

    engine = PrivacyPolicyEngine(
        PrivacyConfig(
            enabled=True,
            mode=PrivacyMode.STANDARD,
            default_decision=PrivacyDecision.ALLOW,
            require_authorization=False,
        )
    )
    result = inspect_docx(
        path,
        context=InspectionContext(
            job_id="job_doc_001",
            source_id="src_doc_001",
            policy_engine=engine,
            source_classification=SourceClassification.PUBLIC,
        ),
    )
    assert result.source_format == "docx"
    assert result.decision == PrivacyDecision.ALLOW


def test_uppercase_pptx_presentation_is_read(tmp_path: Path) -> None:
    import zipfile

    from video_scribe.privacy.adapters.pptx import _hidden_slide_ids

    path = tmp_path / "upper.pptx"
    presentation = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:sldIdLst><p:sldId id="256" show="0" r:id="rId2" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/>'
        "</p:sldIdLst></p:presentation>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("PPT/Presentation.xml", presentation)
        archive.writestr(
            "ppt/slides/_rels/slide1.xml.rels",
            '<?xml version="1.0"?><Relationships '
            'xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/slide" Target="slides/slide1.xml"/>'
            "</Relationships>",
        )
        archive.writestr(
            "ppt/slides/slide1.xml",
            '<?xml version="1.0"?>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'show="0"/>',
        )
    hidden = _hidden_slide_ids(path)
    assert 256 in hidden
