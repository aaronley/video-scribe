"""The single unified Privacy Shield egress gateway (ADR-02 / ADR-08 / ADR-10).

This module is the **only** place in the repository allowed to instantiate an
``httpx.Client``/``httpx.AsyncClient``. All other modules must obtain clients
from here, including legacy non-privacy workflows via the passthrough helpers.
"""

from __future__ import annotations

import ipaddress
import secrets
import socket
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx

from video_scribe.cancellation import CancelToken, raise_if_cancelled
from video_scribe.config import PrivacyConfig
from video_scribe.privacy.audit import PrivacyAuditLogger
from video_scribe.privacy.keystore import LocalKeyProvider
from video_scribe.privacy.models import (
    ImmutableOutboundPayload,
    PrivacyGatewayError,
    PrivacyPolicyError,
    PrivacyValidationError,
    compute_outbound_request_sha256,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.validator import require_allow
from video_scribe.schemas.privacy import (
    ApprovalDispatchState,
    ApprovedRequest,
    AuthorizationRecord,
    DestinationTrustClass,
    PrivacyDecision,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    ValidationResult,
)
from video_scribe.state.store import JobStore

DNSResolver = Callable[[str, int], Sequence[str]]

_EXTENSION_KEY = "vs_privacy"
_RETRYABLE_STATUS = frozenset({429, 503})
_DEFAULT_PORTS = {"http": 80, "https": 443}


def default_dns_resolver(host: str, port: int) -> Sequence[str]:
    """Resolve ``host`` to literal IP strings using the OS resolver."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _effective_port(scheme: str, port: int | None) -> int:
    return int(port or _DEFAULT_PORTS.get(scheme, 443))


def _parse_utc(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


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
        if authorization is None:
            raise PrivacyPolicyError(
                "authorization is required before dispatch",
                reason_codes=(ReasonCode.AUTHORIZATION_MISSING,),
                decision=PrivacyDecision.LOCAL_ONLY,
            )
        require_allow(validation)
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
    ) -> httpx.Response:
        """Send a frozen payload through the guarded transport with bounded retries."""
        token = cancel_token or self.cancel_token
        attempts = 0
        current = approval
        while True:
            raise_if_cancelled(token)
            client = self.create_sync_client(timeout=timeout)
            try:
                request = self._build_request(client, payload, current, headers, timeout)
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
    ) -> httpx.Response:
        """Async twin of :meth:`dispatch_sync`; SQLite work never spans an ``await``."""
        token = cancel_token or self.cancel_token
        attempts = 0
        current = approval
        while True:
            raise_if_cancelled(token)
            client = self.create_async_client(timeout=timeout)
            try:
                request = self._build_request(client, payload, current, headers, timeout)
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
        request.extensions[_EXTENSION_KEY] = {
            "approval_id": approval.approval_id,
            "dispatch_nonce": secrets.token_hex(16),
        }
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
        self, request: httpx.Request, *, wire_bytes: bytes | None = None
    ) -> ApprovedRequest:
        """Run the ten pre-dispatch checks and CAS the approval to ``DISPATCHING``."""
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
        self._check_cancel()
        if self.policy_engine.is_offline:
            raise _gateway_error(
                "offline mode forbids all egress", ReasonCode.OFFLINE_MODE
            )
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
        self._resolve_and_validate(
            destination.host,
            _effective_port(destination.scheme, destination.port),
            destination.trust_class,
        )
        self._consume_approval(
            approval,
            request,
            canonical_url,
            wire_bytes if wire_bytes is not None else request.content,
        )
        self._apply_credentials(request, destination)
        return approval

    def _consume_approval(
        self,
        approval: ApprovedRequest,
        request: httpx.Request,
        canonical_url: str,
        wire_bytes: bytes,
    ) -> None:
        """All SQLite checks + CAS run in one short, non-async transaction."""
        expired_error: PrivacyGatewayError | None = None
        with self.store.session():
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
                if not self.store.transition_approval_state(
                    current.approval_id, "ISSUED", "DISPATCHING"
                ):
                    raise _gateway_error(
                        "approval was consumed concurrently (replay denied)",
                        ReasonCode.AUTHORIZATION_MISSING,
                    )
        if expired_error is not None:
            raise expired_error

    def _check_cancel(self) -> None:
        token = self.cancel_token
        if token is not None and token.is_cancelled:
            raise _gateway_error(
                "job was cancelled", ReasonCode.JOB_CANCELLED
            )

    # ------------------------------------------------------------------ DNS
    def _resolve_and_validate(
        self,
        host: str,
        port: int,
        trust_class: DestinationTrustClass,
    ) -> None:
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
        with self.store.session():
            self.store.transition_approval_state(
                approval_id, "DISPATCHING", state.value
            )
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

    def record_unknown_outcome(self, approval_id: str) -> None:
        approval = self.store.load_privacy_approval(approval_id)
        if approval is None:
            return
        self.store.transition_approval_state(
            approval_id,
            "DISPATCHING",
            ApprovalDispatchState.UNKNOWN_REQUEST_OUTCOME.value,
        )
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
        if self.policy_engine.is_offline:
            raise _gateway_error(
                "offline mode forbids endpoint probes", ReasonCode.OFFLINE_MODE
            )
        normalized, destination = self.policy_engine.normalize_and_check_destination(
            url,
            model_id=model_id,
            purpose=purpose,
            destination_id=destination_id,
        )
        self._resolve_and_validate(
            destination.host,
            _effective_port(destination.scheme, destination.port),
            destination.trust_class,
        )
        client = create_passthrough_sync_client(
            timeout=timeout, transport=self.inner_transport
        )
        try:
            request = client.build_request(
                method, normalized, headers=dict(headers or {}), timeout=timeout
            )
            self._apply_credentials(request, destination)
            return client.send(request)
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


class PrivacyGuardedTransport(httpx.BaseTransport):
    """Sync transport that consumes a signed approval before hitting the wire."""

    def __init__(
        self,
        gateway: PrivacyGateway,
        *,
        inner_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.gateway = gateway
        self._inner = (
            inner_transport or gateway.inner_transport or httpx.HTTPTransport()
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # Freeze the exact bytes first: no cached ``request.content`` and no
        # stream can change between validation and transmission (P1-1).
        wire_bytes = b"".join(cast(Iterable[bytes], request.stream))
        request.stream = httpx.ByteStream(wire_bytes)
        request._content = wire_bytes
        approval = self.gateway.authorize_request(request, wire_bytes=wire_bytes)
        try:
            response = self._inner.handle_request(request)
        except httpx.TransportError as exc:
            self.gateway.record_unknown_outcome(approval.approval_id)
            raise PrivacyGatewayError(
                f"outbound request outcome is unknown ({type(exc).__name__}); "
                "automatic retry is forbidden",
                reason_codes=(ReasonCode.UNKNOWN_REQUEST_OUTCOME,),
                decision=PrivacyDecision.BLOCK,
            ) from exc
        self.gateway.record_response(approval.approval_id, response)
        return response

    def close(self) -> None:
        self._inner.close()


class PrivacyGuardedAsyncTransport(httpx.AsyncBaseTransport):
    """Async transport with identical checks; SQLite never spans an ``await``."""

    def __init__(
        self,
        gateway: PrivacyGateway,
        *,
        inner_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.gateway = gateway
        self._inner = (
            inner_transport or gateway.inner_async_transport or httpx.AsyncHTTPTransport()
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # Consume the stream *before* opening any SQLite transaction: the
        # transaction must never span an await (P1-1 / ADR-08).
        wire_bytes = await _read_async_stream(request.stream)
        request.stream = _StaticAsyncStream(wire_bytes)
        request._content = wire_bytes
        approval = self.gateway.authorize_request(request, wire_bytes=wire_bytes)
        try:
            response = await self._inner.handle_async_request(request)
        except httpx.TransportError as exc:
            self.gateway.record_unknown_outcome(approval.approval_id)
            raise PrivacyGatewayError(
                f"outbound request outcome is unknown ({type(exc).__name__}); "
                "automatic retry is forbidden",
                reason_codes=(ReasonCode.UNKNOWN_REQUEST_OUTCOME,),
                decision=PrivacyDecision.BLOCK,
            ) from exc
        self.gateway.record_response(approval.approval_id, response)
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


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
