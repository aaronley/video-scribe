"""The single unified Privacy Shield egress gateway (ADR-02 / ADR-08 / ADR-10).

This module is the **only** place in the repository allowed to instantiate an
``httpx.Client``/``httpx.AsyncClient``. All other modules must obtain clients
from here, including legacy non-privacy workflows via the passthrough helpers.
"""

from __future__ import annotations

import contextvars
import ipaddress
import os
import secrets
import socket
import ssl
import stat
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from video_scribe.cancellation import CancelToken, raise_if_cancelled
from video_scribe.config import PrivacyConfig
from video_scribe.privacy._shared import is_link_or_reparse
from video_scribe.privacy._shared import parse_utc_timestamp as _parse_utc
from video_scribe.privacy.audit import PrivacyAuditLogger
from video_scribe.privacy.keystore import LocalKeyProvider
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    PrivacyGatewayError,
    PrivacyPolicyError,
    PrivacyValidationError,
    TaskRequestBudget,
    compute_outbound_request_sha256,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.validator import require_allow
from video_scribe.schemas.document_ir import BlockType
from video_scribe.schemas.privacy import (
    ApprovalDispatchState,
    ApprovedRequest,
    AuthorizationRecord,
    DestinationTrustClass,
    EvidenceCoverageStatus,
    OpenAIStructuredWireEnvelopeAllowlist,
    PayloadProfile,
    PrivacyDecision,
    ProcessingProfile,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    StructuredTaskContent,
    ValidationResult,
)
from video_scribe.state.store import JobStore

DNSResolver = Callable[[str, int], Sequence[str]]

_EXTENSION_KEY = "vs_privacy"
_ROUTE_EXTENSION_KEY = "vs_privacy_proxy_spec"
_RETRYABLE_STATUS = frozenset({429, 503})
_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class _ResolvedProxySpec:
    """A fully validated corporate proxy route for one dispatch."""

    proxy_url: str
    ca_bundle_path: str | None = None
    ssl_context: ssl.SSLContext | None = None
    proxy_host: str = ""
    proxy_port: int = 0
    resolved_ips: tuple[str, ...] = ()


@dataclass(frozen=True)
class _PinnedRoute:
    """The policy-validated TCP targets a single request is allowed to dial."""

    dest_host: str
    dest_port: int
    dest_ips: tuple[str, ...]
    proxy_spec: _ResolvedProxySpec | None

    @property
    def dial_target(self) -> tuple[str, int, tuple[str, ...]]:
        spec = self.proxy_spec
        if spec is not None:
            return spec.proxy_host, spec.proxy_port, spec.resolved_ips
        return self.dest_host, self.dest_port, self.dest_ips


_ACTIVE_PINNED_ROUTE: contextvars.ContextVar[_PinnedRoute | None] = contextvars.ContextVar(
    "video_scribe_privacy_pinned_route", default=None
)


def _normalize_connect_host(host: Any) -> str:
    text = str(host or "").strip().lower()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return text.split("%", 1)[0]


def _install_pinned_backend(transport: Any) -> None:
    """Wrap a fresh httpx pool backend so dials must match the active pinned route."""
    pool = getattr(transport, "_pool", None)
    backend = getattr(pool, "_network_backend", None)
    if pool is None or backend is None:
        return
    if isinstance(backend, (_PinnedSyncNetworkBackend, _PinnedAsyncNetworkBackend)):
        return
    wrapper: Any = (
        _PinnedAsyncNetworkBackend(backend)
        if isinstance(transport, httpx.AsyncHTTPTransport)
        else _PinnedSyncNetworkBackend(backend)
    )
    pool._network_backend = wrapper


class _PinnedSyncNetworkBackend:
    """Dial only the pre-resolved IPs bound to the current request context."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        route = _ACTIVE_PINNED_ROUTE.get()
        if route is None:
            raise _gateway_error(
                "missing pinned route context for outbound connection",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            )
        expected_host, expected_port, addresses = route.dial_target
        if (
            not addresses
            or _normalize_connect_host(host) != expected_host
            or int(port) != expected_port
        ):
            raise _gateway_error(
                "TCP connect target does not match the pinned privacy route",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            )
        last_error: Exception | None = None
        for address in addresses:
            try:
                return self._inner.connect_tcp(
                    host=address,
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_error = exc
        if last_error is None:  # pragma: no cover - guarded by the empty check above
            raise _gateway_error(
                "pinned privacy route has no dialable address",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            )
        raise last_error


class _PinnedAsyncNetworkBackend:
    """Async twin of :class:`_PinnedSyncNetworkBackend`."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        route = _ACTIVE_PINNED_ROUTE.get()
        if route is None:
            raise _gateway_error(
                "missing pinned route context for outbound connection",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            )
        expected_host, expected_port, addresses = route.dial_target
        if (
            not addresses
            or _normalize_connect_host(host) != expected_host
            or int(port) != expected_port
        ):
            raise _gateway_error(
                "TCP connect target does not match the pinned privacy route",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            )
        last_error: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    host=address,
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_error = exc
        if last_error is None:  # pragma: no cover - guarded by the empty check above
            raise _gateway_error(
                "pinned privacy route has no dialable address",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            )
        raise last_error


def _canonical_authority(host: str, port: int | None) -> str:
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    return authority


def default_dns_resolver(host: str, port: int) -> Sequence[str]:
    """Resolve ``host`` to literal IP strings using the OS resolver."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _effective_port(scheme: str, port: int | None) -> int:
    return int(port or _DEFAULT_PORTS.get(scheme, 443))


def _gateway_error(
    message: str,
    *codes: ReasonCode,
    decision: PrivacyDecision = PrivacyDecision.BLOCK,
) -> PrivacyGatewayError:
    return PrivacyGatewayError(message, reason_codes=codes, decision=decision)


class PrivacyGateway:
    """Issue approvals, own guarded HTTP clients, and atomically consume approvals."""

    def __init__(
        self,
        *,
        store: JobStore,
        policy_engine: PrivacyPolicyEngine | None = None,
        keystore: LocalKeyProvider | None = None,
        config: PrivacyConfig | None = None,
        dns_resolver: DNSResolver | None = None,
        audit: PrivacyAuditLogger | None = None,
        clock: Callable[[], datetime] | None = None,
        credentials: Mapping[str, str] | None = None,
        cancel_token: CancelToken | None = None,
        max_retries: int = 1,
        timeout: float = 120.0,
        inner_transport: httpx.BaseTransport | None = None,
        inner_async_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.store = store
        self.config = config or (policy_engine.config if policy_engine else PrivacyConfig())
        self.policy_engine = policy_engine or PrivacyPolicyEngine(self.config)
        self.keystore = keystore or LocalKeyProvider(
            work_dir=store.work_dir, state_db_path=store.state_db_path
        )
        self.audit = audit or PrivacyAuditLogger(store, config=self.config.audit)
        self.dns_resolver: DNSResolver = dns_resolver or default_dns_resolver
        self._clock = clock or (lambda: datetime.now(UTC))
        self._credentials: dict[str, str] = dict(credentials or {})
        self.cancel_token = cancel_token
        self.max_retries = max(0, int(max_retries))
        self.timeout = float(timeout)
        self.inner_transport = inner_transport
        self.inner_async_transport = inner_async_transport
        self._direct_sync_transport: httpx.HTTPTransport | None = None
        self._direct_async_transport: httpx.AsyncHTTPTransport | None = None
        self._proxy_sync_transports: dict[
            tuple[str, str | None, tuple[str, ...]], httpx.HTTPTransport
        ] = {}
        self._proxy_async_transports: dict[
            tuple[str, str | None, tuple[str, ...]], httpx.AsyncHTTPTransport
        ] = {}
        self._last_direct_ips: dict[tuple[str, int], tuple[str, ...]] = {}
        self._last_policy_fingerprint: str | None = None
        self._pool_lock = threading.Lock()
        self._retired_async_transports: list[httpx.AsyncBaseTransport] = []

    # ------------------------------------------------------------------ credentials
    def bind_credential(self, destination_id: str, authorization_header: str) -> None:
        self._credentials[str(destination_id)] = str(authorization_header)

    def _apply_credentials(self, request: httpx.Request, destination: Any) -> None:
        token = self._credentials.get(destination.destination_id)
        scheme = request.url.scheme
        host = request.url.host.lower()
        port = _effective_port(scheme, request.url.port)
        bound = _effective_port(destination.scheme, destination.port)
        if (
            token
            and scheme == destination.scheme
            and host == destination.host.lower()
            and port == bound
        ):
            request.headers["authorization"] = token
        else:
            request.headers.pop("authorization", None)

    # ------------------------------------------------------------------ proxy trust
    def _verify_org_policy(self) -> None:
        """Fail closed when the runtime no longer satisfies the locked org policy."""
        from video_scribe.privacy.governance import verify_runtime_org_policy

        status = verify_runtime_org_policy(self.config)
        if status.locked_failure:
            raise PrivacyPolicyError(
                "organizational privacy policy failed integrity verification",
                reason_codes=(ReasonCode.OFFLINE_MODE, ReasonCode.STALE_POLICY),
                decision=PrivacyDecision.BLOCK,
            )
        if status.error_code == "runtime_policy_mismatch":
            raise PrivacyPolicyError(
                "effective privacy policy no longer satisfies the locked org policy",
                reason_codes=(ReasonCode.STALE_POLICY,),
                decision=PrivacyDecision.BLOCK,
            )

    def _resolve_proxy_spec(self, destination: Any) -> _ResolvedProxySpec | None:
        """Return the validated corporate proxy route, or ``None`` for direct egress."""
        trust_class = destination.trust_class
        if trust_class == DestinationTrustClass.LOCAL_TRUSTED_RUNTIME:
            return None
        proxy = self.config.proxy
        if proxy.mode == "direct_only":
            return None
        if trust_class != DestinationTrustClass.APPROVED_CLOUD:
            return None
        if (
            proxy.proxy_hosts_locked_empty
            or not proxy.proxy_url
            or not proxy.allowed_proxy_hosts
        ):
            raise _gateway_error(
                "corporate proxy trust boundary is empty or incomplete",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            )
        parts = urlsplit(proxy.proxy_url)
        scheme = parts.scheme.lower()
        proxy_host = (parts.hostname or "").lower()
        port = parts.port or _DEFAULT_PORTS.get(scheme, 443)
        if not proxy_host or proxy_host not in set(proxy.allowed_proxy_hosts):
            raise _gateway_error(
                "corporate proxy host is not allowlisted",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            )
        try:
            raw_addresses = list(self.dns_resolver(proxy_host, port))
        except OSError as exc:
            raise _gateway_error(
                "corporate proxy DNS resolution failed",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            ) from exc
        if not raw_addresses:
            raise _gateway_error(
                "corporate proxy DNS resolution returned no addresses",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            )
        validated_ips: list[str] = []
        seen_ips: set[str] = set()
        for raw in raw_addresses:
            try:
                address = ipaddress.ip_address(str(raw).split("%", 1)[0])
            except ValueError as exc:
                raise _gateway_error(
                    "corporate proxy DNS returned a non-IP address",
                    ReasonCode.NETWORK_POLICY_VIOLATION,
                ) from exc
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            if scheme == "http":
                if (
                    proxy.require_tls_proxy
                    or not proxy.allow_loopback_http_proxy
                    or not address.is_loopback
                ):
                    raise _gateway_error(
                        "plaintext corporate proxies require an explicit loopback exception",
                        ReasonCode.NETWORK_POLICY_VIOLATION,
                    )
            else:
                if (
                    address.is_unspecified
                    or address.is_link_local
                    or address.is_multicast
                    or address.is_reserved
                ):
                    raise _gateway_error(
                        "corporate proxy resolved to a forbidden address",
                        ReasonCode.NETWORK_POLICY_VIOLATION,
                    )
                if address.is_loopback and not proxy.allow_loopback_http_proxy:
                    raise _gateway_error(
                        "corporate proxy resolved to loopback without an explicit exception",
                        ReasonCode.NETWORK_POLICY_VIOLATION,
                    )
            canonical = str(address)
            if canonical not in seen_ips:
                seen_ips.add(canonical)
                validated_ips.append(canonical)
        ssl_context: ssl.SSLContext | None = None
        if proxy.ca_bundle_path:
            raw_ca_path = Path(proxy.ca_bundle_path).expanduser()
            if ".." in raw_ca_path.parts:
                raise _gateway_error(
                    "corporate proxy CA bundle path must not contain parent traversal",
                    ReasonCode.NETWORK_POLICY_VIOLATION,
                )
            ca_path = Path(os.path.abspath(str(raw_ca_path)))
            if is_link_or_reparse(ca_path) or is_link_or_reparse(ca_path.parent):
                raise _gateway_error(
                    "corporate proxy CA bundle path must not be a symlink or reparse point",
                    ReasonCode.NETWORK_POLICY_VIOLATION,
                )
            posix_mount_allowlist = (
                "/",
                "/var",
                "/tmp",
                "/etc",
                "/private",
                "/private/var",
                "/private/tmp",
                "/private/etc",
            )
            ancestor = ca_path.parent.parent
            while ancestor != ancestor.parent:
                if os.name == "posix" and str(ancestor) in posix_mount_allowlist:
                    break
                if is_link_or_reparse(ancestor):
                    raise _gateway_error(
                        "corporate proxy CA bundle ancestor must not be a symlink or reparse point",
                        ReasonCode.NETWORK_POLICY_VIOLATION,
                    )
                ancestor = ancestor.parent
            max_ca_bytes = 4 * 1024 * 1024
            try:
                descriptor = os.open(
                    str(ca_path),
                    os.O_RDONLY
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_BINARY", 0),
                )
            except OSError as exc:
                raise _gateway_error(
                    "corporate proxy CA bundle could not be opened safely",
                    ReasonCode.NETWORK_POLICY_VIOLATION,
                ) from exc
            try:
                ca_stat = os.fstat(descriptor)
                if not stat.S_ISREG(ca_stat.st_mode):
                    raise _gateway_error(
                        "corporate proxy CA bundle is not a regular file",
                        ReasonCode.NETWORK_POLICY_VIOLATION,
                    )
                if ca_stat.st_size > max_ca_bytes:
                    raise _gateway_error(
                        "corporate proxy CA bundle exceeds maximum allowed size",
                        ReasonCode.NETWORK_POLICY_VIOLATION,
                    )
                raw_ca = os.read(descriptor, max_ca_bytes + 1)
                if len(raw_ca) > max_ca_bytes:
                    raise _gateway_error(
                        "corporate proxy CA bundle exceeds maximum allowed size",
                        ReasonCode.NETWORK_POLICY_VIOLATION,
                    )
                while len(raw_ca) < ca_stat.st_size:
                    chunk = os.read(descriptor, ca_stat.st_size - len(raw_ca))
                    if not chunk:
                        break
                    raw_ca += chunk
            finally:
                os.close(descriptor)
            try:
                ca_text = raw_ca.decode("utf-8")
                if not ca_text.strip():
                    raise _gateway_error(
                        "corporate proxy CA bundle is empty",
                        ReasonCode.NETWORK_POLICY_VIOLATION,
                    )
                ssl_context = ssl.create_default_context(cadata=ca_text)
            except PrivacyGatewayError:
                raise
            except (
                UnicodeDecodeError,
                UnicodeEncodeError,
                TypeError,
                ValueError,
                OSError,
                ssl.SSLError,
            ) as exc:
                raise _gateway_error(
                    "corporate proxy CA bundle could not be loaded",
                    ReasonCode.NETWORK_POLICY_VIOLATION,
                ) from exc
        return _ResolvedProxySpec(
            proxy_url=proxy.proxy_url,
            ca_bundle_path=proxy.ca_bundle_path,
            ssl_context=ssl_context,
            proxy_host=proxy_host,
            proxy_port=port,
            resolved_ips=tuple(validated_ips),
        )

    def _transport_for_spec(
        self, spec: _ResolvedProxySpec | None
    ) -> httpx.BaseTransport:
        if self.inner_transport is not None:
            return self.inner_transport
        with self._pool_lock:
            if spec is None:
                if self._direct_sync_transport is None:
                    transport = httpx.HTTPTransport(trust_env=False)
                    _install_pinned_backend(transport)
                    self._direct_sync_transport = transport
                return self._direct_sync_transport
            cache_key = (spec.proxy_url, spec.ca_bundle_path, spec.resolved_ips)
            proxy_transport = self._proxy_sync_transports.get(cache_key)
            if proxy_transport is None:
                proxy_transport = httpx.HTTPTransport(
                    verify=spec.ssl_context or True,
                    proxy=httpx.Proxy(url=spec.proxy_url, ssl_context=spec.ssl_context),
                    trust_env=False,
                )
                _install_pinned_backend(proxy_transport)
                self._proxy_sync_transports[cache_key] = proxy_transport
            return proxy_transport

    def _async_transport_for_spec(
        self, spec: _ResolvedProxySpec | None
    ) -> httpx.AsyncBaseTransport:
        if self.inner_async_transport is not None:
            return self.inner_async_transport
        with self._pool_lock:
            if spec is None:
                if self._direct_async_transport is None:
                    transport = httpx.AsyncHTTPTransport(trust_env=False)
                    _install_pinned_backend(transport)
                    self._direct_async_transport = transport
                return self._direct_async_transport
            cache_key = (spec.proxy_url, spec.ca_bundle_path, spec.resolved_ips)
            proxy_transport = self._proxy_async_transports.get(cache_key)
            if proxy_transport is None:
                proxy_transport = httpx.AsyncHTTPTransport(
                    verify=spec.ssl_context or True,
                    proxy=httpx.Proxy(url=spec.proxy_url, ssl_context=spec.ssl_context),
                    trust_env=False,
                )
                _install_pinned_backend(proxy_transport)
                self._proxy_async_transports[cache_key] = proxy_transport
            return proxy_transport

    def _build_probe_transport(self, spec: _ResolvedProxySpec | None) -> httpx.BaseTransport:
        if self.inner_transport is not None:
            return self.inner_transport
        transport = (
            httpx.HTTPTransport(trust_env=False)
            if spec is None
            else httpx.HTTPTransport(
                verify=spec.ssl_context or True,
                proxy=httpx.Proxy(url=spec.proxy_url, ssl_context=spec.ssl_context),
                trust_env=False,
            )
        )
        _install_pinned_backend(transport)
        return transport

    def _detach_sync_transports_locked(self) -> list[httpx.BaseTransport]:
        """Swap out every sync pool; the caller closes them outside the lock."""
        retired: list[httpx.BaseTransport] = []
        if self._direct_sync_transport is not None:
            retired.append(self._direct_sync_transport)
            self._direct_sync_transport = None
        retired.extend(self._proxy_sync_transports.values())
        self._proxy_sync_transports.clear()
        return retired

    def _retire_async_transports_locked(self) -> None:
        """Park async pools for ``aclose``; never drop them unclosed."""
        if self._direct_async_transport is not None:
            self._retired_async_transports.append(self._direct_async_transport)
            self._direct_async_transport = None
        self._retired_async_transports.extend(self._proxy_async_transports.values())
        self._proxy_async_transports.clear()

    def _evict_stale_transports(
        self, policy_fingerprint: str, route: _PinnedRoute
    ) -> None:
        retired_sync: list[httpx.BaseTransport] = []
        with self._pool_lock:
            policy_changed = (
                self._last_policy_fingerprint is not None
                and self._last_policy_fingerprint != policy_fingerprint
            )
            self._last_policy_fingerprint = policy_fingerprint
            if policy_changed:
                retired_sync.extend(self._detach_sync_transports_locked())
                self._retire_async_transports_locked()
                self._last_direct_ips.clear()
            if route.proxy_spec is None:
                key = (route.dest_host, route.dest_port)
                previous = self._last_direct_ips.get(key)
                self._last_direct_ips[key] = route.dest_ips
                if len(self._last_direct_ips) > 256:
                    self._last_direct_ips.clear()
                    self._last_direct_ips[key] = route.dest_ips
                if previous is not None and previous != route.dest_ips:
                    if self._direct_sync_transport is not None:
                        retired_sync.append(self._direct_sync_transport)
                        self._direct_sync_transport = None
                    # P1-1: mirror the sync eviction for the async keep-alive pool.
                    if self._direct_async_transport is not None:
                        self._retired_async_transports.append(
                            self._direct_async_transport
                        )
                        self._direct_async_transport = None
        for transport in retired_sync:
            transport.close()

    def close(self) -> None:
        with self._pool_lock:
            retired = self._detach_sync_transports_locked()
            self._last_direct_ips.clear()
            self._last_policy_fingerprint = None
        for transport in retired:
            transport.close()

    async def aclose(self) -> None:
        with self._pool_lock:
            retired_sync = self._detach_sync_transports_locked()
            retired_async = list(self._retired_async_transports)
            self._retired_async_transports.clear()
            if self._direct_async_transport is not None:
                retired_async.append(self._direct_async_transport)
                self._direct_async_transport = None
            retired_async.extend(self._proxy_async_transports.values())
            self._proxy_async_transports.clear()
            self._last_direct_ips.clear()
            self._last_policy_fingerprint = None
        for transport in retired_sync:
            transport.close()
        for async_transport in retired_async:
            await async_transport.aclose()

    # ------------------------------------------------------------------ clients
    def create_sync_client(
        self,
        *,
        inner_transport: httpx.BaseTransport | None = None,
        timeout: float | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Client:
        transport = PrivacyGuardedTransport(self, inner_transport=inner_transport)
        return httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            verify=True,
            mounts=None,
            timeout=self.timeout if timeout is None else timeout,
            headers=dict(headers or {}),
        )

    def create_async_client(
        self,
        *,
        inner_transport: httpx.AsyncBaseTransport | None = None,
        timeout: float | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.AsyncClient:
        transport = PrivacyGuardedAsyncTransport(self, inner_transport=inner_transport)
        return httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            verify=True,
            mounts=None,
            timeout=self.timeout if timeout is None else timeout,
            headers=dict(headers or {}),
        )

    # ------------------------------------------------------------------ issuance
    def issue_approval(
        self,
        payload: ImmutableOutboundPayload,
        validation: ValidationResult,
        authorization: AuthorizationRecord | None,
        *,
        ttl_sec: int = 300,
    ) -> ApprovedRequest:
        """Validate, sign, and atomically persist a one-shot outbound approval."""
        self._verify_org_policy()
        self._reject_local_only_egress()
        if authorization is None:
            raise PrivacyPolicyError(
                "authorization is required before dispatch",
                reason_codes=(ReasonCode.AUTHORIZATION_MISSING,),
                decision=PrivacyDecision.LOCAL_ONLY,
            )
        require_allow(validation)
        self._verify_validation_evidence(validation, payload.request_sha256)
        if validation.request_sha256 != payload.request_sha256:
            raise PrivacyValidationError(
                "validation is bound to a different payload digest",
                reason_codes=(ReasonCode.PAYLOAD_MISMATCH,),
                decision=PrivacyDecision.BLOCK,
            )
        if validation.policy_fingerprint != self.policy_engine.policy_fingerprint:
            raise PrivacyPolicyError(
                "validation was produced under a stale policy fingerprint",
                reason_codes=(ReasonCode.STALE_POLICY,),
                decision=PrivacyDecision.BLOCK,
            )
        evaluation = self.policy_engine.evaluate_findings(
            (),
            source_classification=authorization.source_classification,
            authorization=authorization,
            purpose=payload.purpose,
            destination_id=payload.destination_id,
        )
        if evaluation.decision != PrivacyDecision.ALLOW:
            raise PrivacyPolicyError(
                "authorization does not permit this request",
                reason_codes=evaluation.reason_codes,
                decision=evaluation.decision,
            )
        job_id = payload.job_id or authorization.job_id
        if not job_id:
            raise PrivacyGatewayError("approval requires a non-empty job_id")
        self._ensure_job(job_id, authorization.source_classification)

        now = self._clock()
        issued_at = now.isoformat(timespec="seconds")
        expires_at = (now + timedelta(seconds=max(1, int(ttl_sec)))).isoformat(
            timespec="seconds"
        )
        approval_id = uuid.uuid4().hex
        fields = {
            "approval_id": approval_id,
            "job_id": job_id,
            "purpose": payload.purpose.value,
            "destination_id": payload.destination_id,
            "model_id": payload.model_id,
            "request_sha256": payload.request_sha256,
            "policy_fingerprint": self.policy_engine.policy_fingerprint,
            "authorization_id": authorization.authorization_id,
            "validation_id": validation.validation_id,
            "issued_at_utc": issued_at,
            "expires_at_utc": expires_at,
        }
        approval = ApprovedRequest(
            approval_id=approval_id,
            job_id=job_id,
            purpose=payload.purpose,
            destination_id=payload.destination_id,
            model_id=payload.model_id,
            request_sha256=payload.request_sha256,
            policy_fingerprint=self.policy_engine.policy_fingerprint,
            authorization_id=authorization.authorization_id,
            validation_id=validation.validation_id,
            dispatch_state=ApprovalDispatchState.ISSUED,
            issued_at_utc=issued_at,
            expires_at_utc=expires_at,
            mac_hex=self.keystore.compute_approval_mac(fields),
        )
        self.store.save_privacy_validation(validation, job_id=job_id)
        with self.store.session():
            stored_authorization = self.store.load_privacy_authorization(
                authorization.authorization_id
            )
            if (
                stored_authorization is not None
                and stored_authorization.revoked_at_utc
            ):
                raise PrivacyPolicyError(
                    "authorization was revoked before approval issuance",
                    reason_codes=(ReasonCode.AUTHORIZATION_REVOKED,),
                    decision=PrivacyDecision.BLOCK,
                )
            self.store.save_privacy_authorization(authorization)
            self.store.save_privacy_approval(approval)
            self.audit.record(
                job_id=job_id,
                event_type="APPROVE",
                policy_fingerprint=approval.policy_fingerprint,
                decision=PrivacyDecision.ALLOW,
                purpose=payload.purpose,
                destination_id=payload.destination_id,
                request_sha256=payload.request_sha256,
                approval_id=approval_id,
            )
        return approval

    # ------------------------------------------------------------- evidence gates
    def _reject_local_only_egress(self) -> None:
        """Fail closed for every egress path when the profile is LOCAL_ONLY."""
        if self.config.effective_processing_profile == ProcessingProfile.LOCAL_ONLY:
            raise PrivacyPolicyError(
                "local-only processing profile forbids all outbound requests",
                reason_codes=(ReasonCode.MEDIA_FORBIDDEN_IN_PROFILE,),
                decision=PrivacyDecision.LOCAL_ONLY,
            )

    def _structured_profile(self) -> bool:
        return self.config.effective_payload_profile in {
            PayloadProfile.STRUCTURED_ONLY,
            PayloadProfile.TASK_MINIMAL,
        }

    def _verify_validation_evidence(
        self,
        validation: ValidationResult | None,
        request_sha256: str,
    ) -> None:
        """Require complete, live, payload-bound evidence (P0-1)."""
        structured = self._structured_profile()
        evidence_required = structured or self.config.require_independent_validation
        if validation is None:
            raise _gateway_error(
                "validation is required before dispatch",
                ReasonCode.UNVALIDATED_CONTEXT,
            )
        if validation.decision != PrivacyDecision.ALLOW:
            raise _gateway_error(
                "validation did not authorize egress",
                ReasonCode.UNVALIDATED_CONTEXT,
            )
        if evidence_required and validation.evidence is None:
            raise _gateway_error(
                "this profile requires validation evidence",
                ReasonCode.UNVALIDATED_CONTEXT,
            )
        evidence = validation.evidence
        if evidence is None:
            return
        expected_payload = self.config.effective_payload_profile
        if evidence.payload_profile != expected_payload:
            raise _gateway_error(
                "validation evidence was issued for a different payload profile",
                ReasonCode.PAYLOAD_MISMATCH,
            )
        expires = _parse_utc(evidence.expires_at_utc)
        if expires is None or expires <= self._clock():
            raise _gateway_error(
                "validation evidence has expired",
                ReasonCode.APPROVAL_EXPIRED,
            )
        if evidence.coverage_status != EvidenceCoverageStatus.COMPLETE:
            raise _gateway_error(
                "validation evidence coverage is incomplete",
                ReasonCode.UNVALIDATED_CONTEXT,
            )
        if evidence.decision != PrivacyDecision.ALLOW:
            raise _gateway_error(
                "validation evidence did not authorize egress",
                ReasonCode.UNVALIDATED_CONTEXT,
            )
        if evidence.request_sha256 != request_sha256:
            raise _gateway_error(
                "validation evidence is bound to a different request",
                ReasonCode.PAYLOAD_MISMATCH,
            )

    @staticmethod
    def _structured_content(wire_bytes: bytes) -> StructuredTaskContent:
        try:
            envelope = OpenAIStructuredWireEnvelopeAllowlist.model_validate_json(wire_bytes)
        except ValidationError:
            raise _gateway_error(
                "structured wire body violates the positive allowlist",
                ReasonCode.PAYLOAD_MISMATCH,
            ) from None
        user_messages = [
            message for message in envelope.messages if message.role == "user"
        ]
        if len(user_messages) != 1:
            raise _gateway_error(
                "structured wire body must carry exactly one user message",
                ReasonCode.PAYLOAD_MISMATCH,
            )
        try:
            return StructuredTaskContent.model_validate_json(user_messages[0].content)
        except ValidationError:
            raise _gateway_error(
                "structured wire body violates the positive allowlist",
                ReasonCode.PAYLOAD_MISMATCH,
            ) from None

    @staticmethod
    def _enforce_permitted_fields(
        content: StructuredTaskContent,
        permitted_field_refs: Sequence[str],
    ) -> None:
        permitted = {str(item) for item in permitted_field_refs}
        permitted_ids = {item.split(":", 1)[0] for item in permitted}
        for block in content.blocks:
            if block.block_id not in permitted_ids:
                raise _gateway_error(
                    f"block {block.block_id!r} was not authorized for egress",
                    ReasonCode.PAYLOAD_MISMATCH,
                )
            fields: set[str] = set()
            if block.text:
                fields.add("text")
            if block.heading_level is not None or block.heading_numbering:
                fields.add("heading")
            if block.code_language:
                fields.add("code")
            if block.table_headers or block.table_rows:
                fields.add("table")
            if (
                block.equation_display
                or block.block_type == BlockType.EQUATION
                or block.symbol_definitions
            ):
                fields.add("equation")
            if (
                block.block_type == BlockType.FIGURE
                or block.chart_nodes
                or block.chart_edges
                or block.chart_series_labels
            ):
                fields.add("chart")
            for field in fields:
                if f"{block.block_id}:{field}" not in permitted:
                    raise _gateway_error(
                        f"field {block.block_id}:{field} was not authorized for egress",
                        ReasonCode.PAYLOAD_MISMATCH,
                    )

    @staticmethod
    def _content_char_count(content: StructuredTaskContent) -> int:
        total = 0
        for block in content.blocks:
            total += len(block.text or "")
            total += len(block.heading_numbering or "")
            total += len(block.code_language or "")
            total += sum(len(cell) for cell in block.table_headers)
            total += sum(len(cell) for row in block.table_rows for cell in row)
            total += sum(
                len(key) + len(value) for key, value in block.symbol_definitions.items()
            )
            total += sum(len(node) for node in block.chart_nodes)
            total += sum(len(item) for edge in block.chart_edges for item in edge)
            total += sum(len(label) for label in block.chart_series_labels)
        total += len(content.target_language or "")
        return total

    def _ensure_job(self, job_id: str, classification: SourceClassification) -> None:
        if self.store.load_privacy_job(job_id) is not None:
            return
        self.store.upsert_privacy_job(
            job_id,
            privacy_mode=self.config.mode,
            state="CLASSIFIED",
            source_classification=classification,
            policy_fingerprint=self.policy_engine.policy_fingerprint,
            policy_snapshot=self.config.model_dump(mode="json"),
        )

    # ------------------------------------------------------------------ dispatch
    def dispatch_sync(
        self,
        payload: ImmutableOutboundPayload,
        approval: ApprovedRequest,
        *,
        cancel_token: CancelToken | None = None,
        timeout: float | None = None,
        headers: Mapping[str, str] | None = None,
        task_budget: TaskRequestBudget | None = None,
        permitted_field_refs: Sequence[str] | None = None,
    ) -> httpx.Response:
        """Send a frozen payload through the guarded transport with bounded retries."""
        token = cancel_token or self.cancel_token
        attempts = 0
        current = approval
        while True:
            raise_if_cancelled(token)
            client = self.create_sync_client(timeout=timeout)
            try:
                request = self._build_request(
                    client,
                    payload,
                    current,
                    headers,
                    timeout,
                    task_budget=task_budget,
                    permitted_field_refs=permitted_field_refs,
                )
                response = client.send(request)
            finally:
                client.close()
            if (
                response.status_code in _RETRYABLE_STATUS
                and attempts < self.max_retries
                and current.dispatch_state != ApprovalDispatchState.COMMITTED
            ):
                attempts += 1
                current = self._reissue_for_retry(
                    payload, current, token, retry_status=response.status_code
                )
                continue
            return response

    async def dispatch_async(
        self,
        payload: ImmutableOutboundPayload,
        approval: ApprovedRequest,
        *,
        cancel_token: CancelToken | None = None,
        timeout: float | None = None,
        headers: Mapping[str, str] | None = None,
        task_budget: TaskRequestBudget | None = None,
        permitted_field_refs: Sequence[str] | None = None,
    ) -> httpx.Response:
        """Async twin of :meth:`dispatch_sync`; SQLite work never spans an ``await``."""
        token = cancel_token or self.cancel_token
        attempts = 0
        current = approval
        while True:
            raise_if_cancelled(token)
            client = self.create_async_client(timeout=timeout)
            try:
                request = self._build_request(
                    client,
                    payload,
                    current,
                    headers,
                    timeout,
                    task_budget=task_budget,
                    permitted_field_refs=permitted_field_refs,
                )
                response = await client.send(request)
            finally:
                await client.aclose()
            if (
                response.status_code in _RETRYABLE_STATUS
                and attempts < self.max_retries
                and current.dispatch_state != ApprovalDispatchState.COMMITTED
            ):
                attempts += 1
                current = self._reissue_for_retry(
                    payload, current, token, retry_status=response.status_code
                )
                continue
            return response

    def _build_request(
        self,
        client: httpx.Client | httpx.AsyncClient,
        payload: ImmutableOutboundPayload,
        approval: ApprovedRequest,
        headers: Mapping[str, str] | None,
        timeout: float | None = None,
        *,
        task_budget: TaskRequestBudget | None = None,
        permitted_field_refs: Sequence[str] | None = None,
    ) -> httpx.Request:
        request_headers = dict(headers or {})
        request_headers["Content-Type"] = payload.content_type
        request = client.build_request(
            payload.method.upper(),
            payload.normalized_url,
            content=payload.body_bytes,
            headers=request_headers,
            timeout=timeout,
        )
        extension: dict[str, Any] = {
            "approval_id": approval.approval_id,
            "dispatch_nonce": secrets.token_hex(16),
        }
        if task_budget is not None:
            extension["task_budget"] = task_budget
        if permitted_field_refs is not None:
            extension["permitted_field_refs"] = tuple(permitted_field_refs)
        request.extensions[_EXTENSION_KEY] = extension
        return request

    def _reissue_for_retry(
        self,
        payload: ImmutableOutboundPayload,
        approval: ApprovedRequest,
        token: CancelToken | None,
        *,
        retry_status: int | None = None,
    ) -> ApprovedRequest:
        raise_if_cancelled(token)
        stored = self.store.load_privacy_approval(approval.approval_id)
        if stored is None:
            raise _gateway_error(
                "cannot re-issue approval: original approval is missing",
                ReasonCode.AUTHORIZATION_MISSING,
            )
        if stored.dispatch_state in {
            ApprovalDispatchState.REVOKED,
            ApprovalDispatchState.EXPIRED,
            ApprovalDispatchState.UNKNOWN_REQUEST_OUTCOME,
        }:
            raise _gateway_error(
                "cannot re-issue approval from a terminal state "
                f"({stored.dispatch_state.value})",
                ReasonCode.AUTHORIZATION_REVOKED,
            )
        if (
            stored.dispatch_state == ApprovalDispatchState.DENIED
            and retry_status not in _RETRYABLE_STATUS
        ):
            raise _gateway_error(
                "cannot re-issue a denied approval", ReasonCode.AUTHORIZATION_MISSING
            )
        now = self._clock()
        stored_expires = _parse_utc(stored.expires_at_utc)
        if stored_expires is None or stored_expires <= now:
            raise _gateway_error(
                "cannot re-issue an expired approval", ReasonCode.APPROVAL_EXPIRED
            )
        validation = self.store.load_privacy_validation(stored.validation_id)
        authorization = self.store.load_privacy_authorization(stored.authorization_id)
        if validation is None or authorization is None:
            raise _gateway_error(
                "cannot re-issue approval: validation or authorization is missing",
                ReasonCode.AUTHORIZATION_MISSING,
            )
        if authorization.revoked_at_utc:
            raise PrivacyPolicyError(
                "cannot re-issue approval: authorization was revoked",
                reason_codes=(ReasonCode.AUTHORIZATION_REVOKED,),
                decision=PrivacyDecision.BLOCK,
            )
        evaluation = self.policy_engine.evaluate_findings(
            (),
            source_classification=authorization.source_classification,
            authorization=authorization,
            purpose=payload.purpose,
            destination_id=payload.destination_id,
        )
        if evaluation.decision != PrivacyDecision.ALLOW:
            raise PrivacyPolicyError(
                "retry re-validation failed",
                reason_codes=evaluation.reason_codes,
                decision=evaluation.decision,
            )
        return self.issue_approval(payload, validation, authorization)

    # ------------------------------------------------------------------ authorization
    def authorize_request(
        self,
        request: httpx.Request,
        *,
        wire_bytes: bytes | None = None,
        task_budget: TaskRequestBudget | None = None,
        permitted_field_refs: Sequence[str] | None = None,
    ) -> ApprovedRequest:
        """Run the ten pre-dispatch checks and CAS the approval to ``DISPATCHING``."""
        self._verify_org_policy()
        extension = request.extensions.pop(_EXTENSION_KEY, None)
        if not isinstance(extension, Mapping):
            raise _gateway_error(
                "request is missing vs_privacy approval extension",
                ReasonCode.AUTHORIZATION_MISSING,
            )
        approval_id = str(extension.get("approval_id") or "")
        nonce = str(extension.get("dispatch_nonce") or "")
        if not approval_id or not nonce:
            raise _gateway_error(
                "approval extension is incomplete",
                ReasonCode.AUTHORIZATION_MISSING,
            )
        raw_budget = extension.get("task_budget")
        if task_budget is None and isinstance(raw_budget, TaskRequestBudget):
            task_budget = raw_budget
        raw_refs = extension.get("permitted_field_refs")
        if permitted_field_refs is None and isinstance(raw_refs, Sequence) and not isinstance(
            raw_refs, (str, bytes)
        ):
            permitted_field_refs = tuple(str(item) for item in raw_refs)
        self._check_cancel()
        if self.policy_engine.is_offline:
            raise _gateway_error(
                "offline mode forbids all egress", ReasonCode.OFFLINE_MODE
            )
        self._reject_local_only_egress()
        approval = self.store.load_privacy_approval(approval_id)
        if approval is None:
            raise _gateway_error(
                "unknown approval id", ReasonCode.AUTHORIZATION_MISSING
            )
        if approval.policy_fingerprint != self.policy_engine.policy_fingerprint:
            raise _gateway_error(
                "policy fingerprint changed since approval", ReasonCode.STALE_POLICY
            )
        canonical_url, destination = self.policy_engine.normalize_and_check_destination(
            str(request.url),
            model_id=approval.model_id,
            purpose=approval.purpose,
            destination_id=approval.destination_id,
        )
        proxy_spec = self._resolve_proxy_spec(destination)
        route = self._build_pinned_route(destination, proxy_spec)
        self._evict_stale_transports(self.policy_engine.policy_fingerprint, route)
        request.extensions[_ROUTE_EXTENSION_KEY] = route
        self._apply_credentials(request, destination)
        self._consume_approval(
            approval,
            request,
            canonical_url,
            wire_bytes if wire_bytes is not None else request.content,
            task_budget=task_budget,
            permitted_field_refs=permitted_field_refs,
        )
        return approval

    def _consume_approval(
        self,
        approval: ApprovedRequest,
        request: httpx.Request,
        canonical_url: str,
        wire_bytes: bytes,
        *,
        task_budget: TaskRequestBudget | None = None,
        permitted_field_refs: Sequence[str] | None = None,
    ) -> None:
        """All SQLite checks + budget reservation + CAS run in one write transaction."""
        expired_error: PrivacyGatewayError | None = None
        with self.store.session(immediate=True):
            current = self.store.load_privacy_approval(approval.approval_id)
            if current is None or current.dispatch_state != ApprovalDispatchState.ISSUED:
                raise _gateway_error(
                    "approval is not in ISSUED state (replay denied)",
                    ReasonCode.AUTHORIZATION_MISSING,
                )
            if not self.keystore.verify_approval_mac(current):
                raise _gateway_error(
                    "approval MAC verification failed",
                    ReasonCode.AUTHORIZATION_MISSING,
                )
            now = self._clock()
            expires = _parse_utc(current.expires_at_utc)
            if expires is None or expires <= now:
                self.store.transition_approval_state(
                    current.approval_id, "ISSUED", "EXPIRED"
                )
                expired_error = _gateway_error(
                    "approval has expired", ReasonCode.APPROVAL_EXPIRED
                )
            else:
                authorization = self.store.load_privacy_authorization(
                    current.authorization_id
                )
                if authorization is None:
                    raise _gateway_error(
                        "associated authorization is missing",
                        ReasonCode.AUTHORIZATION_MISSING,
                    )
                if authorization.revoked_at_utc:
                    raise _gateway_error(
                        "associated authorization was revoked",
                        ReasonCode.AUTHORIZATION_REVOKED,
                    )
                auth_expires = _parse_utc(authorization.expires_at_utc)
                if auth_expires is None or auth_expires <= now:
                    raise _gateway_error(
                        "associated authorization has expired",
                        ReasonCode.APPROVAL_EXPIRED,
                    )
                evaluation = self.policy_engine.evaluate_findings(
                    (),
                    source_classification=authorization.source_classification,
                    authorization=authorization,
                    purpose=current.purpose,
                    destination_id=current.destination_id,
                )
                if evaluation.decision != PrivacyDecision.ALLOW:
                    raise PrivacyPolicyError(
                        "authorization no longer permits this request",
                        reason_codes=evaluation.reason_codes,
                        decision=evaluation.decision,
                    )
                if current.policy_fingerprint != self.policy_engine.policy_fingerprint:
                    raise _gateway_error(
                        "policy fingerprint mismatch", ReasonCode.STALE_POLICY
                    )
                content_type = request.headers.get("content-type", "")
                rebuilt = compute_outbound_request_sha256(
                    method=request.method,
                    normalized_url=canonical_url,
                    destination_id=current.destination_id,
                    model_id=current.model_id,
                    purpose=current.purpose,
                    content_type=content_type,
                    body_bytes=wire_bytes,
                )
                if rebuilt != current.request_sha256:
                    raise _gateway_error(
                        "wire payload does not match the approved digest",
                        ReasonCode.PAYLOAD_MISMATCH,
                    )
                self._enforce_structured_dispatch(
                    current,
                    wire_bytes,
                    permitted_field_refs=permitted_field_refs,
                )
                content = (
                    self._structured_content(wire_bytes)
                    if self._structured_profile()
                    else None
                )
                if content is not None:
                    budget = task_budget or TaskRequestBudget()
                    block_ids = tuple(block.block_id for block in content.blocks)
                    chars_delta = self._content_char_count(content)
                    tokens_delta = max(1, (chars_delta + 3) // 4)
                    reserved, reason, _ = self.store.reserve_privacy_disclosure_budget(
                        job_id=current.job_id,
                        task_id=content.task_id,
                        processing_profile=self.config.effective_processing_profile.value,
                        payload_profile=self.config.effective_payload_profile.value,
                        policy_fingerprint=self.policy_engine.policy_fingerprint,
                        block_ids=block_ids,
                        chars_delta=chars_delta,
                        tokens_est_delta=tokens_delta,
                        budget=budget,
                    )
                    if not reserved:
                        raise PrivacyPolicyError(
                            f"disclosure budget exceeded: {reason}",
                            reason_codes=(ReasonCode.DISCLOSURE_BUDGET_EXCEEDED,),
                            decision=PrivacyDecision.BLOCK,
                        )
                    self.store.save_privacy_dispatch_reservation(
                        current.approval_id,
                        job_id=current.job_id,
                        task_id=content.task_id,
                        block_ids=block_ids,
                        chars_delta=chars_delta,
                        tokens_est_delta=tokens_delta,
                    )
                if not self.store.transition_approval_state(
                    current.approval_id, "ISSUED", "DISPATCHING"
                ):
                    raise _gateway_error(
                        "approval was consumed concurrently (replay denied)",
                        ReasonCode.AUTHORIZATION_MISSING,
                    )
        if expired_error is not None:
            raise expired_error

    def _enforce_structured_dispatch(
        self,
        approval: ApprovedRequest,
        wire_bytes: bytes,
        *,
        permitted_field_refs: Sequence[str] | None = None,
    ) -> None:
        """Defense-in-depth FR-01/FR-04 gate immediately before egress."""
        self._reject_local_only_egress()
        validation = self.store.load_privacy_validation(approval.validation_id)
        evidence = validation.evidence if validation is not None else None
        structured = self._structured_profile()
        if evidence is not None and evidence.payload_profile in {
            PayloadProfile.STRUCTURED_ONLY,
            PayloadProfile.TASK_MINIMAL,
        }:
            structured = True
        self._verify_validation_evidence(validation, approval.request_sha256)
        if structured:
            content = self._structured_content(wire_bytes)
            if permitted_field_refs is not None:
                self._enforce_permitted_fields(content, permitted_field_refs)

    def _check_cancel(self) -> None:
        token = self.cancel_token
        if token is not None and token.is_cancelled:
            raise _gateway_error(
                "job was cancelled", ReasonCode.JOB_CANCELLED
            )

    def _build_pinned_route(
        self,
        destination: Any,
        proxy_spec: _ResolvedProxySpec | None,
    ) -> _PinnedRoute:
        dest_ips = self._validate_destination_host_for_route(destination, proxy_spec)
        return _PinnedRoute(
            dest_host=_normalize_connect_host(destination.host),
            dest_port=_effective_port(destination.scheme, destination.port),
            dest_ips=dest_ips,
            proxy_spec=proxy_spec,
        )

    def _validate_destination_host_for_route(
        self,
        destination: Any,
        proxy_spec: _ResolvedProxySpec | None,
    ) -> tuple[str, ...]:
        if proxy_spec is None:
            return self._resolve_and_validate(
                destination.host,
                _effective_port(destination.scheme, destination.port),
                destination.trust_class,
            )
        # Under corporate_explicit, external domain DNS is performed by the
        # validated corporate proxy; still reject literal private/loopback IPs.
        raw_host = str(destination.host).split("%", 1)[0]
        try:
            literal = ipaddress.ip_address(raw_host)
        except ValueError:
            return ()
        if isinstance(literal, ipaddress.IPv6Address) and literal.ipv4_mapped:
            literal = literal.ipv4_mapped
        _validate_address(literal, destination.trust_class, destination.host)
        return ()

    # ------------------------------------------------------------------ DNS
    def _resolve_and_validate(
        self,
        host: str,
        port: int,
        trust_class: DestinationTrustClass,
    ) -> tuple[str, ...]:
        try:
            addresses = list(self.dns_resolver(host, port))
        except OSError as exc:
            raise _gateway_error(
                f"DNS resolution failed for {host}",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            ) from exc
        if not addresses:
            raise _gateway_error(
                f"DNS resolution returned no addresses for {host}",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            )
        validated: list[str] = []
        seen: set[str] = set()
        for raw in addresses:
            try:
                address = ipaddress.ip_address(str(raw).split("%", 1)[0])
            except ValueError as exc:
                raise _gateway_error(
                    f"DNS returned a non-IP address for {host}",
                    ReasonCode.NETWORK_POLICY_VIOLATION,
                ) from exc
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            _validate_address(address, trust_class, host)
            canonical = str(address)
            if canonical not in seen:
                seen.add(canonical)
                validated.append(canonical)
        return tuple(validated)

    # ------------------------------------------------------------------ outcomes
    def record_response(self, approval_id: str, response: httpx.Response) -> None:
        state = (
            ApprovalDispatchState.DENIED
            if response.status_code in _RETRYABLE_STATUS
            else ApprovalDispatchState.COMMITTED
        )
        event = "DENY" if state == ApprovalDispatchState.DENIED else "COMMITTED"
        approval = self.store.load_privacy_approval(approval_id)
        if approval is None:
            return
        decision = (
            PrivacyDecision.BLOCK
            if state == ApprovalDispatchState.DENIED
            else PrivacyDecision.ALLOW
        )
        with self.store.session(immediate=True):
            moved = self.store.transition_approval_state(
                approval_id, "DISPATCHING", state.value
            )
            if moved:
                self._settle_dispatch_reservation(approval_id, consumed=True)
            self.audit.record(
                job_id=approval.job_id,
                event_type=event,
                policy_fingerprint=approval.policy_fingerprint,
                decision=decision,
                purpose=approval.purpose,
                destination_id=approval.destination_id,
                request_sha256=approval.request_sha256,
                approval_id=approval_id,
            )

    def _settle_dispatch_reservation(self, approval_id: str, *, consumed: bool) -> None:
        """Move an in-flight reservation to committed or release a proven pre-wire fail."""
        reservation = self.store.load_privacy_dispatch_reservation(approval_id)
        if reservation is None:
            return
        if consumed:
            self.store.consume_privacy_disclosure_budget(
                reservation["job_id"],
                reservation["task_id"],
                block_ids=reservation["block_ids"],
                chars_delta=reservation["chars_delta"],
                tokens_est_delta=reservation["tokens_est_delta"],
            )
        else:
            self.store.release_privacy_disclosure_budget(
                reservation["job_id"],
                reservation["task_id"],
                block_ids=reservation["block_ids"],
                chars_delta=reservation["chars_delta"],
                tokens_est_delta=reservation["tokens_est_delta"],
                approval_id=approval_id,
            )
        self.store.delete_privacy_dispatch_reservation(approval_id)

    def record_prewire_failure(self, approval_id: str) -> None:
        """Release budget only when the request provably never reached the wire."""
        approval = self.store.load_privacy_approval(approval_id)
        if approval is None:
            return
        with self.store.session(immediate=True):
            moved = self.store.transition_approval_state(
                approval_id, "DISPATCHING", ApprovalDispatchState.DENIED.value
            )
            if moved:
                self._settle_dispatch_reservation(approval_id, consumed=False)
            self.audit.record(
                job_id=approval.job_id,
                event_type="DENY",
                policy_fingerprint=approval.policy_fingerprint,
                decision=PrivacyDecision.BLOCK,
                purpose=approval.purpose,
                destination_id=approval.destination_id,
                request_sha256=approval.request_sha256,
                approval_id=approval_id,
                reason_codes=(ReasonCode.NETWORK_POLICY_VIOLATION,),
            )

    def record_unknown_outcome(self, approval_id: str) -> None:
        approval = self.store.load_privacy_approval(approval_id)
        if approval is None:
            return
        with self.store.session(immediate=True):
            moved = self.store.transition_approval_state(
                approval_id,
                "DISPATCHING",
                ApprovalDispatchState.UNKNOWN_REQUEST_OUTCOME.value,
            )
            if moved:
                # Ambiguous dispatch: conservatively commit, never release.
                self._settle_dispatch_reservation(approval_id, consumed=True)
            self.audit.record(
                job_id=approval.job_id,
                event_type="UNKNOWN_REQUEST_OUTCOME",
                policy_fingerprint=approval.policy_fingerprint,
                decision=PrivacyDecision.BLOCK,
                purpose=approval.purpose,
                destination_id=approval.destination_id,
                request_sha256=approval.request_sha256,
                approval_id=approval_id,
                reason_codes=(ReasonCode.UNKNOWN_REQUEST_OUTCOME,),
            )

    # ------------------------------------------------------------------ probe
    def probe(
        self,
        url: str,
        *,
        model_id: str = "",
        purpose: RequestPurpose = RequestPurpose.ENDPOINT_PROBE,
        destination_id: str | None = None,
        timeout: float | None = None,
        headers: Mapping[str, str] | None = None,
        method: str = "GET",
    ) -> httpx.Response:
        """Policy-checked connectivity probe; ``offline`` raises with zero requests."""
        self._verify_org_policy()
        if self.policy_engine.is_offline:
            raise _gateway_error(
                "offline mode forbids endpoint probes", ReasonCode.OFFLINE_MODE
            )
        self._reject_local_only_egress()
        normalized, destination = self.policy_engine.normalize_and_check_destination(
            url,
            model_id=model_id,
            purpose=purpose,
            destination_id=destination_id,
        )
        proxy_spec = self._resolve_proxy_spec(destination)
        route = self._build_pinned_route(destination, proxy_spec)
        client = create_passthrough_sync_client(
            timeout=timeout,
            transport=self._build_probe_transport(proxy_spec),
        )
        try:
            request = client.build_request(
                method, normalized, headers=dict(headers or {}), timeout=timeout
            )
            self._apply_credentials(request, destination)
            token = _ACTIVE_PINNED_ROUTE.set(route)
            try:
                return client.send(request)
            finally:
                _ACTIVE_PINNED_ROUTE.reset(token)
        finally:
            client.close()


def _validate_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    trust_class: DestinationTrustClass,
    host: str,
) -> None:
    if trust_class == DestinationTrustClass.LOCAL_TRUSTED_RUNTIME:
        if not address.is_loopback:
            raise _gateway_error(
                f"local trusted destination {host} resolved to non-loopback {address}",
                ReasonCode.NETWORK_POLICY_VIOLATION,
            )
        return
    if trust_class != DestinationTrustClass.APPROVED_CLOUD:
        raise _gateway_error(
            f"destination {host} has trust class {trust_class.value} that is not dispatchable",
            ReasonCode.UNAPPROVED_DESTINATION,
        )
    forbidden = (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
        or address.is_reserved
        or not address.is_global
    )
    if forbidden:
        raise _gateway_error(
            f"approved cloud destination {host} resolved to forbidden address {address}",
            ReasonCode.NETWORK_POLICY_VIOLATION,
        )


class _StaticAsyncStream(httpx.AsyncByteStream):
    """Replay an already-consumed wire body to the inner async transport."""

    def __init__(self, content: bytes) -> None:
        self._content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._content


async def _read_async_stream(stream: Any) -> bytes:
    """Consume a sync or async httpx request stream before any SQLite transaction."""
    if hasattr(stream, "__aiter__"):
        chunks = [chunk async for chunk in stream]
    else:
        chunks = list(stream)
    return b"".join(chunks)


def authorization_grants_external_share(
    gateway: PrivacyGateway,
    authorization: AuthorizationRecord | None,
    source_classification: SourceClassification,
) -> bool:
    """True only when a live, unrevoked authorization still evaluates to ALLOW."""
    if authorization is None or gateway.policy_engine.is_offline:
        return False
    revoked = bool(authorization.revoked_at_utc)
    try:
        stored = gateway.store.load_privacy_authorization(
            authorization.authorization_id
        )
        revoked = revoked or bool(stored is not None and stored.revoked_at_utc)
        if stored is None:
            revoked = revoked or any(
                str(row.get("authorization_id")) == authorization.authorization_id
                and bool(row.get("revoked_at_utc"))
                for row in gateway.store.list_privacy_authorizations(
                    authorization.job_id
                )
            )
        evaluation = gateway.policy_engine.evaluate_findings(
            (),
            source_classification=source_classification,
            authorization=authorization,
        )
    except Exception:
        # Corrupt or unreadable authorization state must fail closed.
        return False
    return not revoked and evaluation.decision == PrivacyDecision.ALLOW


class PrivacyGuardedTransport(httpx.BaseTransport):
    """Sync transport that consumes a signed approval before hitting the wire."""

    def __init__(
        self,
        gateway: PrivacyGateway,
        *,
        inner_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.gateway = gateway
        self._injected = inner_transport or gateway.inner_transport

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # Freeze the exact bytes first: no cached ``request.content`` and no
        # stream can change between validation and transmission (P1-1).
        wire_bytes = b"".join(cast(Iterable[bytes], request.stream))
        request.stream = httpx.ByteStream(wire_bytes)
        request._content = wire_bytes
        approval = self.gateway.authorize_request(request, wire_bytes=wire_bytes)
        route = request.extensions.pop(_ROUTE_EXTENSION_KEY, None)
        pinned = route if isinstance(route, _PinnedRoute) else None
        try:
            inner = self._injected or self.gateway._transport_for_spec(
                pinned.proxy_spec if pinned is not None else None
            )
        except BaseException:
            self.gateway.record_prewire_failure(approval.approval_id)
            raise
        token = _ACTIVE_PINNED_ROUTE.set(pinned)
        try:
            try:
                response = inner.handle_request(request)
            except httpx.TransportError as exc:
                self.gateway.record_unknown_outcome(approval.approval_id)
                raise PrivacyGatewayError(
                    f"outbound request outcome is unknown ({type(exc).__name__}); "
                    "automatic retry is forbidden",
                    reason_codes=(ReasonCode.UNKNOWN_REQUEST_OUTCOME,),
                    decision=PrivacyDecision.BLOCK,
                ) from exc
        finally:
            _ACTIVE_PINNED_ROUTE.reset(token)
        self.gateway.record_response(approval.approval_id, response)
        return response

    def close(self) -> None:
        if self._injected is not None:
            self._injected.close()


class PrivacyGuardedAsyncTransport(httpx.AsyncBaseTransport):
    """Async transport with identical checks; SQLite never spans an ``await``."""

    def __init__(
        self,
        gateway: PrivacyGateway,
        *,
        inner_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.gateway = gateway
        self._injected = inner_transport or gateway.inner_async_transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # Consume the stream *before* opening any SQLite transaction: the
        # transaction must never span an await (P1-1 / ADR-08).
        wire_bytes = await _read_async_stream(request.stream)
        request.stream = _StaticAsyncStream(wire_bytes)
        request._content = wire_bytes
        approval = self.gateway.authorize_request(request, wire_bytes=wire_bytes)
        route = request.extensions.pop(_ROUTE_EXTENSION_KEY, None)
        pinned = route if isinstance(route, _PinnedRoute) else None
        try:
            inner = self._injected or self.gateway._async_transport_for_spec(
                pinned.proxy_spec if pinned is not None else None
            )
        except BaseException:
            self.gateway.record_prewire_failure(approval.approval_id)
            raise
        token = _ACTIVE_PINNED_ROUTE.set(pinned)
        try:
            try:
                response = await inner.handle_async_request(request)
            except httpx.TransportError as exc:
                self.gateway.record_unknown_outcome(approval.approval_id)
                raise PrivacyGatewayError(
                    f"outbound request outcome is unknown ({type(exc).__name__}); "
                    "automatic retry is forbidden",
                    reason_codes=(ReasonCode.UNKNOWN_REQUEST_OUTCOME,),
                    decision=PrivacyDecision.BLOCK,
                ) from exc
        finally:
            _ACTIVE_PINNED_ROUTE.reset(token)
        self.gateway.record_response(approval.approval_id, response)
        return response

    async def aclose(self) -> None:
        if self._injected is not None:
            await self._injected.aclose()


def create_passthrough_sync_client(
    *,
    timeout: float | None = None,
    headers: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """Build a non-privacy client for legacy workflows (Track 1C will migrate them)."""
    return httpx.Client(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        verify=True,
        mounts=None,
        timeout=timeout,
        headers=dict(headers or {}),
    )


def create_passthrough_async_client(
    *,
    timeout: float | None = None,
    headers: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Async twin of :func:`create_passthrough_sync_client`."""
    return httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        verify=True,
        mounts=None,
        timeout=timeout,
        headers=dict(headers or {}),
    )


def create_mock_sync_transport(
    handler: Callable[[httpx.Request], httpx.Response],
) -> httpx.BaseTransport:
    """Build an offline sync MockTransport inside gateway.py (keeps AST guard 0-exception)."""
    return httpx.MockTransport(handler)


def create_mock_async_transport(
    handler: Callable[[httpx.Request], Any],
) -> httpx.AsyncBaseTransport:
    """Build an offline async MockTransport inside gateway.py (keeps AST guard 0-exception)."""
    return httpx.MockTransport(handler)


def build_mock_json_response(
    status_code: int,
    payload: Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
) -> httpx.Response:
    """Construct an ``httpx.Response`` inside gateway.py for offline benchmarks."""
    return httpx.Response(status_code, json=dict(payload), headers=dict(headers or {}))


__all__ = [
    "DNSResolver",
    "PrivacyGateway",
    "PrivacyGuardedAsyncTransport",
    "PrivacyGuardedTransport",
    "build_mock_json_response",
    "create_mock_async_transport",
    "create_mock_sync_transport",
    "create_passthrough_async_client",
    "create_passthrough_sync_client",
    "default_dns_resolver",
]
