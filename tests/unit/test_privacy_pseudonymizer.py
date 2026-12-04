"""Track 3A: encrypted mapping envelope, placeholder bijection, and local restore."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from video_scribe.privacy.keystore import LocalKeyProvider
from video_scribe.privacy.models import (
    PrivacyKeystoreError,
    PrivacyPolicyError,
)
from video_scribe.privacy.pseudonymizer import (
    MAPPING_FORMAT_VERSION,
    MAPPING_MAGIC,
    EncryptedMappingStore,
    Pseudonymizer,
    restore_locally,
    validate_cloud_placeholders,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    PrivacyViewMetadata,
)
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    ReasonCode,
    SourceClassification,
    SourceRef,
)

JOB_ID = "job-1"
EMAIL = "alice@example.com"


class _StateStore:
    def __init__(self) -> None:
        self.versions: dict[str, int] = {}
        self.advanced: list[tuple[str, int]] = []

    def get_privacy_mapping_version(self, job_id: str) -> int:
        return self.versions.get(job_id, 0)

    def advance_privacy_mapping_version(self, job_id: str, version: int) -> int:
        current = self.get_privacy_mapping_version(job_id)
        if version <= current:
            raise ValueError("mapping version must strictly advance")
        self.versions[job_id] = version
        self.advanced.append((job_id, version))
        return version


class _AuditSink:
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    def record(self, **kwargs: object) -> None:
        self.events.append(dict(kwargs))


def _iso(delta: timedelta) -> str:
    return (datetime.now(UTC) + delta).isoformat()


def _key(tmp_path: Path, name: str = "master.key") -> LocalKeyProvider:
    return LocalKeyProvider(
        key_file_path=tmp_path / name,
        prefer_keyring=False,
        allow_memory_fallback=False,
    )


def _store(
    tmp_path: Path,
    *,
    job_id: str = JOB_ID,
    scope: str = "job",
    state_store: _StateStore | None = None,
    allow_persistent: bool = True,
    encrypt_at_rest: bool = True,
    key_provider: LocalKeyProvider | None = None,
    path: Path | None = None,
) -> EncryptedMappingStore:
    return EncryptedMappingStore(
        path or tmp_path / "store" / "deep" / "mappings.enc",
        job_id=job_id,
        scope=scope,
        key_provider=key_provider or _key(tmp_path),
        allow_persistent=allow_persistent,
        encrypt_at_rest=encrypt_at_rest,
        state_store=state_store,
    )


def _finding(
    text: str,
    span: tuple[int, int],
    *,
    detector_id: str = "privacy.semantic.email",
    category: MarkCategory = MarkCategory.TEXT_ENTITY,
    policy_reason: ReasonCode | None = None,
) -> PrivacyFinding:
    return PrivacyFinding(
        finding_id=f"finding-{span[0]}-{span[1]}",
        source=SourceRef(job_id=JOB_ID, source_id="src-1"),
        category=category,
        detector_id=detector_id,
        detector_version="1.0.0",
        text_span=span,
        policy_reason=policy_reason,
    )


def _auth(
    job_id: str = JOB_ID,
    *,
    issued: str | None = None,
    expires: str | None = None,
    revoked: str | None = None,
    allowed_categories: tuple[MarkCategory, ...] = (),
) -> AuthorizationRecord:
    return AuthorizationRecord(
        authorization_id="auth-1",
        job_id=job_id,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner",
        allowed_categories=allowed_categories,
        issued_at_utc=issued or _iso(timedelta(minutes=-1)),
        expires_at_utc=expires or _iso(timedelta(hours=1)),
        revoked_at_utc=revoked,
    )


def _block(
    text: str = "",
    *,
    block_id: str = "b1",
    block_type: BlockType = BlockType.PARAGRAPH,
    **kwargs: object,
) -> DocumentBlock:
    return DocumentBlock(block_id=block_id, block_type=block_type, text=text, **kwargs)


def _doc(
    blocks: list[DocumentBlock],
    *,
    title: str = "",
    job_id: str = JOB_ID,
    mapping_scope: str | None = "job",
    view_kind: str = "sanitized",
    restored: bool = False,
) -> MergedDocument:
    return MergedDocument(
        job_id=job_id,
        title=title,
        source_video="video.mp4",
        blocks=blocks,
        privacy_view=PrivacyViewMetadata(
            view_kind=view_kind,
            policy_fingerprint="fp-1",
            restored=restored,
            mapping_scope=mapping_scope,
        ),
    )


# --------------------------------------------------------------------- escaping
def test_escape_literal_placeholders_is_self_closing_bijection() -> None:
    assert Pseudonymizer.escape_literal_placeholders("[PERSON_042]") == "[[VS_ESC:PERSON_042]]"
    assert Pseudonymizer.escape_literal_placeholders("[[VS_ESC:") == "[[VS_ESC:ESC]]"
    assert (
        Pseudonymizer.escape_literal_placeholders("a [[VS_ESC:EMAIL_002]] b [EMAIL_001]")
        == "a [[VS_ESC:ESC]]EMAIL_002]] b [[VS_ESC:EMAIL_001]]"
    )
    assert (
        Pseudonymizer.escape_literal_placeholders("[[VS_ESC:ESC]]")
        == "[[VS_ESC:ESC]]ESC]]"
    )


# ---------------------------------------------------------------------- encode
def test_pseudonymize_escapes_gaps_and_reuses_placeholders() -> None:
    pseudo = Pseudonymizer(job_id=JOB_ID)
    text = f"see [PERSON_042] and {EMAIL} today"
    start = text.index(EMAIL)
    projected = pseudo.pseudonymize_text(
        text, [_finding(text, (start, start + len(EMAIL)))]
    )
    assert projected == "see [[VS_ESC:PERSON_042]] and [EMAIL_001] today"
    second = pseudo.pseudonymize_text(
        EMAIL, [_finding(EMAIL, (0, len(EMAIL)))]
    )
    assert second == "[EMAIL_001]"
    assert pseudo.mapping_snapshot() == {"[EMAIL_001]": {"plaintext": EMAIL, "tag": "EMAIL"}}


def test_pseudonymize_non_reversible_redacts_without_mapping() -> None:
    pseudo = Pseudonymizer(job_id=JOB_ID, reversible=False)
    projected = pseudo.pseudonymize_text(EMAIL, [_finding(EMAIL, (0, len(EMAIL)))])
    assert projected == "[REDACTED_EMAIL]"
    assert pseudo.mapping_snapshot() == {}
    assert pseudo.known_placeholders() == frozenset()


@pytest.mark.parametrize(
    ("category", "reason", "expected"),
    [
        (MarkCategory.PROTECTED, None, ReasonCode.PROTECTED_MARK),
        (MarkCategory.SECRET_BODY, None, ReasonCode.SECRET_BODY),
        (MarkCategory.SECRET_BODY, ReasonCode.CREDENTIAL_DETECTED, ReasonCode.CREDENTIAL_DETECTED),
        (MarkCategory.TEXT_ENTITY, ReasonCode.CREDENTIAL_DETECTED, ReasonCode.CREDENTIAL_DETECTED),
    ],
)
def test_pseudonymize_rejects_protected_and_credential_findings(
    category: MarkCategory, reason: ReasonCode | None, expected: ReasonCode
) -> None:
    pseudo = Pseudonymizer(job_id=JOB_ID)
    finding = _finding(EMAIL, (0, len(EMAIL)), category=category, policy_reason=reason)
    with pytest.raises(PrivacyPolicyError) as excinfo:
        pseudo.pseudonymize_text(EMAIL, [finding])
    assert expected in excinfo.value.reason_codes
    assert excinfo.value.decision == PrivacyDecision.BLOCK


def test_pseudonymize_preserve_syntax_skips_fences_and_macros() -> None:
    pseudo = Pseudonymizer(job_id=JOB_ID)
    fenced = "```\ncode\n```"
    assert pseudo.pseudonymize_text(
        fenced, [_finding(fenced, (0, 3))]
    ) == fenced
    macro = "\\email alice@example.com"
    assert pseudo.pseudonymize_text(macro, [_finding(macro, (0, 6))]) == macro
    assert pseudo.pseudonymize_text(
        macro, [_finding(macro, (0, 6))], preserve_syntax=False
    ) == "[EMAIL_001] alice@example.com"


# ----------------------------------------------------------------- persistence
def test_persist_requires_store_and_permission() -> None:
    with pytest.raises(PrivacyPolicyError):
        Pseudonymizer(job_id=JOB_ID).persist()
    with pytest.raises(PrivacyPolicyError):
        Pseudonymizer(job_id=JOB_ID, allow_persistent=True).persist()


def test_mapping_store_roundtrip_and_envelope(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert not store.exists()
    version = store.save({"[EMAIL_001]": {"plaintext": EMAIL, "tag": "EMAIL"}})
    assert version == 1
    entries, loaded = store.load()
    assert loaded == 1
    assert entries == {"[EMAIL_001]": {"plaintext": EMAIL, "tag": "EMAIL"}}
    raw = store.path.read_bytes()
    assert EMAIL.encode() not in raw
    envelope = json.loads(raw.decode("utf-8"))
    assert set(envelope) == {
        "magic",
        "format_version",
        "job_id",
        "scope",
        "mapping_version",
        "salt_b64",
        "nonce_b64",
        "ciphertext_b64",
    }
    assert envelope["magic"] == MAPPING_MAGIC
    assert envelope["format_version"] == MAPPING_FORMAT_VERSION
    assert envelope["job_id"] == JOB_ID
    assert envelope["scope"] == "job"
    assert len(base64.b64decode(envelope["salt_b64"])) == 32
    assert len(base64.b64decode(envelope["nonce_b64"])) == 12
    assert store.load()[1] == 1


def test_mapping_store_advances_versions(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.save({}) == 1
    assert store.save({}) == 2
    with pytest.raises(PrivacyKeystoreError):
        store.save({}, mapping_version=2)
    assert store.save({}, mapping_version=5) == 5


def test_mapping_store_scope_mismatch(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save({})
    with pytest.raises(PrivacyKeystoreError):
        store.load(expected_job_id="job-2")
    with pytest.raises(PrivacyKeystoreError):
        store.load(expected_scope="collection:col-1")


def test_mapping_store_tamper_and_bad_magic(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save({"[EMAIL_001]": {"plaintext": EMAIL, "tag": "EMAIL"}})
    envelope = json.loads(store.path.read_text(encoding="utf-8"))
    ciphertext = bytearray(base64.b64decode(envelope["ciphertext_b64"]))
    ciphertext[-1] ^= 0xFF
    envelope["ciphertext_b64"] = base64.b64encode(bytes(ciphertext)).decode("ascii")
    store.path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(PrivacyKeystoreError, match="authentication failed"):
        store.load()

    store.save({})
    envelope = json.loads(store.path.read_text(encoding="utf-8"))
    envelope["magic"] = "VSMP0"
    store.path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(PrivacyKeystoreError, match="magic"):
        store.load()


def test_mapping_store_state_store_advance_and_rollback(tmp_path: Path) -> None:
    state = _StateStore()
    store = _store(tmp_path, state_store=state)
    assert store.save({}) == 1
    assert state.advanced == [(JOB_ID, 1)]
    assert store.save({}) == 2
    assert state.versions[JOB_ID] == 2

    stale = _store(tmp_path, state_store=state)
    state.versions[JOB_ID] = 5
    with pytest.raises(PrivacyKeystoreError):
        stale.load()
    state.versions[JOB_ID] = 2
    with pytest.raises(PrivacyKeystoreError):
        stale.load(min_mapping_version=3)


def test_mapping_store_fail_closed_configuration(tmp_path: Path) -> None:
    with pytest.raises(PrivacyKeystoreError):
        _store(tmp_path, allow_persistent=False).save({})
    with pytest.raises(PrivacyKeystoreError):
        _store(tmp_path, encrypt_at_rest=False).save({})

    memory = LocalKeyProvider(
        prefer_keyring=False, allow_memory_fallback=True
    )
    assert not memory.is_persistent
    with pytest.raises(PrivacyKeystoreError):
        _store(tmp_path, key_provider=memory).save({})

    target = tmp_path / "store" / "deep" / "mappings.enc"
    inside = LocalKeyProvider(
        key_file_path=target.parent / "inside.key",
        prefer_keyring=False,
        allow_memory_fallback=False,
    )
    with pytest.raises(PrivacyKeystoreError):
        _store(tmp_path, key_provider=inside).save({})


def test_mapping_store_exists_and_delete(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.exists() is False
    store.save({})
    assert store.exists() is True
    store.delete()
    assert store.exists() is False


def test_mapping_epoch_modes(tmp_path: Path) -> None:
    first = Pseudonymizer(job_id=JOB_ID)
    second = Pseudonymizer(job_id=JOB_ID)
    assert first.mapping_epoch()
    assert first.mapping_epoch() != second.mapping_epoch()

    store = _store(tmp_path)
    persistent = Pseudonymizer(job_id=JOB_ID, allow_persistent=True, store=store)
    assert persistent.persist() == 1
    assert persistent.mapping_epoch() == "v1"
    loaded = Pseudonymizer.load_from_store(store, expected_job_id=JOB_ID)
    assert loaded.mapping_epoch() == "v1"


# -------------------------------------------------------------------- validate
def test_validate_cloud_placeholders_clean_document() -> None:
    document = _doc(
        [
            _block(
                "[EMAIL_001]",
                table_headers=["[EMAIL_001]"],
                table_rows=[["[EMAIL_001]"]],
                mermaid_code="flow [EMAIL_001]",
                heading_numbering="[EMAIL_001]",
            )
        ],
        title="Report [EMAIL_001]",
    )
    report = validate_cloud_placeholders(document, {"[EMAIL_001]"})
    assert report.valid is True
    assert report.unknown_placeholders == ()
    assert report.malformed_placeholders == ()
    assert report.malformed_escapes == ()
    assert report.missing_placeholders == ()
    assert report.ambiguous_block_ids == ()
    assert report.title_anomalies == ()


def test_validate_cloud_placeholders_detects_malformed_and_unknown() -> None:
    text = (
        "bad [email_001] [PERSON_01] [PERSON_001abc] [PERSON_001 "
        "and [[VS_ESC:PERSON_01]]"
    )
    document = _doc([_block(text)])
    report = validate_cloud_placeholders(document, frozenset())
    assert "[email_001]" in report.malformed_placeholders
    assert "[PERSON_01]" in report.malformed_placeholders
    assert "[PERSON_001abc]" in report.malformed_placeholders
    assert "[PERSON_001" in report.malformed_placeholders
    assert any("VS_ESC:PERSON_01" in item for item in report.malformed_escapes)
    assert report.ambiguous_block_ids == ("b1",)
    assert report.valid is False

    unknown_doc = _doc([_block("[PHONE_999]")], title="[PHONE_999]")
    unknown_report = validate_cloud_placeholders(unknown_doc, frozenset())
    assert unknown_report.unknown_placeholders == ("[PHONE_999]",)
    assert unknown_report.ambiguous_block_ids == ("b1",)
    assert unknown_report.title_anomalies == ("[PHONE_999]",)


def test_validate_cloud_placeholders_tracks_missing_without_tainting() -> None:
    document = _doc([_block("[EMAIL_001]")])
    report = validate_cloud_placeholders(
        document,
        {"[EMAIL_001]"},
        expected_placeholders={"[EMAIL_001]", "[PHONE_002]"},
    )
    assert report.missing_placeholders == ("[PHONE_002]",)
    assert report.ambiguous_block_ids == ()
    assert report.valid is False


def test_validate_cloud_placeholders_detects_obfuscated_tokens() -> None:
    document = _doc([_block("a [PER\u200bSON_001] b ［ＰＥＲＳＯＮ_００１］")])
    report = validate_cloud_placeholders(document, frozenset())
    assert "[PERSON_001]" in report.malformed_placeholders
    assert report.valid is False


def test_validate_cloud_placeholders_title_anomalies_stay_separate() -> None:
    document = _doc([_block("clean")], title="[email_001]")
    report = validate_cloud_placeholders(document, frozenset())
    assert "[email_001]" in report.title_anomalies
    assert "[email_001]" in report.malformed_placeholders
    assert report.ambiguous_block_ids == ()


# --------------------------------------------------------------------- restore
def _sanitized_with_email(block_id: str = "b1") -> tuple[MergedDocument, Pseudonymizer]:
    pseudo = Pseudonymizer(job_id=JOB_ID)
    placeholder = pseudo.pseudonymize_text(EMAIL, [_finding(EMAIL, (0, len(EMAIL)))])
    document = _doc(
        [
            _block(
                f"email {placeholder}",
                block_id=block_id,
                table_headers=[placeholder],
                table_rows=[[placeholder]],
                mermaid_code=f"flow {placeholder}",
                heading_numbering=placeholder,
            )
        ],
        title=f"Report {placeholder}",
    )
    return document, pseudo


def test_restore_happy_path_is_bijective_and_non_destructive() -> None:
    document, pseudo = _sanitized_with_email()
    sink = _AuditSink()
    restored, report = restore_locally(
        document,
        pseudonymizer=pseudo,
        authorization=_auth(),
        audit_sink=sink,
    )
    assert report.valid is True
    assert restored is not document
    assert restored.title == f"Report {EMAIL}"
    block = restored.blocks[0]
    assert block.text == f"email {EMAIL}"
    assert block.table_headers == [EMAIL]
    assert block.table_rows == [[EMAIL]]
    assert block.mermaid_code == f"flow {EMAIL}"
    assert block.heading_numbering == EMAIL
    assert block.redaction_uncertain is False
    assert restored.privacy_view is not None
    assert restored.privacy_view.view_kind == "local_full"
    assert restored.privacy_view.restored is True
    assert restored.privacy_view.shareable_external is False
    assert restored.privacy_view.mapping_scope == "job"
    assert restored.privacy_view.unverified_block_ids == ()
    assert document.blocks[0].text == "email [EMAIL_001]"
    assert document.title == "Report [EMAIL_001]"
    assert len(sink.events) == 1
    assert sink.events[0]["event_type"] == "RESTORE"
    assert EMAIL not in str(sink.events[0])


def test_restore_decodes_escaped_literals() -> None:
    pseudo = Pseudonymizer(job_id=JOB_ID)
    document = _doc(
        [_block("[[VS_ESC:EMAIL_002]]")],
        title="literal [[VS_ESC:PERSON_042]] and [[VS_ESC:ESC]]",
    )
    restored, report = restore_locally(
        document, pseudonymizer=pseudo, authorization=_auth()
    )
    assert report.valid is True
    assert restored.title == "literal [PERSON_042] and [[VS_ESC:"
    assert restored.blocks[0].text == "[EMAIL_002]"


def test_restore_marks_unknown_placeholders_unverified() -> None:
    pseudo = Pseudonymizer(job_id=JOB_ID)
    document = _doc([_block("id [PHONE_999]")])
    restored, report = restore_locally(
        document, pseudonymizer=pseudo, authorization=_auth()
    )
    assert report.unknown_placeholders == ("[PHONE_999]",)
    assert report.valid is False
    assert restored.blocks[0].text == "id [PHONE_999]"
    assert restored.blocks[0].redaction_uncertain is True
    assert restored.privacy_view is not None
    assert restored.privacy_view.unverified_block_ids == ("b1",)


@pytest.mark.parametrize(
    ("auth", "expected"),
    [
        (_auth(revoked=_iso(timedelta(minutes=-5))), ReasonCode.AUTHORIZATION_REVOKED),
        (_auth(expires=_iso(timedelta(minutes=-5))), ReasonCode.APPROVAL_EXPIRED),
        (_auth(job_id="job-2"), ReasonCode.AUTHORIZATION_MISSING),
        (
            _auth(allowed_categories=(MarkCategory.CODE_ID,)),
            ReasonCode.AUTHORIZATION_MISSING,
        ),
    ],
)
def test_restore_rejects_invalid_authorization(
    auth: AuthorizationRecord, expected: ReasonCode
) -> None:
    document, pseudo = _sanitized_with_email()
    with pytest.raises(PrivacyPolicyError) as excinfo:
        restore_locally(document, pseudonymizer=pseudo, authorization=auth)
    assert expected in excinfo.value.reason_codes


def test_restore_requires_sanitized_non_restored_view() -> None:
    pseudo = Pseudonymizer(job_id=JOB_ID)
    local_full = _doc([_block("x")], view_kind="local_full")
    with pytest.raises(PrivacyPolicyError):
        restore_locally(local_full, pseudonymizer=pseudo, authorization=_auth())
    restored_view = _doc([_block("x")], restored=True)
    with pytest.raises(PrivacyPolicyError):
        restore_locally(restored_view, pseudonymizer=pseudo, authorization=_auth())


def test_restore_collection_scope() -> None:
    scope = "collection:col-1"
    pseudo = Pseudonymizer(job_id=JOB_ID, scope=scope)
    placeholder = pseudo.pseudonymize_text(EMAIL, [_finding(EMAIL, (0, len(EMAIL)))])
    document = _doc([_block(placeholder)], mapping_scope=scope)
    restored, report = restore_locally(
        document,
        pseudonymizer=pseudo,
        authorization=_auth(job_id="col-1"),
        expected_job_id=JOB_ID,
        expected_scope=scope,
    )
    assert report.valid is True
    assert restored.blocks[0].text == EMAIL
    with pytest.raises(PrivacyPolicyError):
        restore_locally(
            document,
            pseudonymizer=pseudo,
            authorization=_auth(job_id="col-1"),
            expected_job_id=JOB_ID,
            expected_scope="job",
        )


def test_restore_from_mapping_store_and_min_version(tmp_path: Path) -> None:
    pseudo = Pseudonymizer(job_id=JOB_ID)
    placeholder = pseudo.pseudonymize_text(EMAIL, [_finding(EMAIL, (0, len(EMAIL)))])
    store = _store(tmp_path)
    version = store.save(pseudo.mapping_snapshot())
    assert version == 1
    document = _doc([_block(placeholder)])

    with pytest.raises(PrivacyKeystoreError):
        restore_locally(
            document,
            mapping_store=store,
            authorization=_auth(),
            min_mapping_version=2,
        )

    restored, report = restore_locally(
        document,
        mapping_store=store,
        authorization=_auth(),
        expected_job_id=JOB_ID,
        expected_scope="job",
        min_mapping_version=1,
    )
    assert report.valid is True
    assert restored.blocks[0].text == EMAIL


def test_restore_requires_mapping_source() -> None:
    document = _doc([_block("x")])
    with pytest.raises(PrivacyPolicyError):
        restore_locally(document, authorization=_auth())
