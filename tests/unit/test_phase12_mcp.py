"""Unit and adversarial tests for Phase 12.1 built-in zero-dependency MCP Server."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from video_scribe import __version__
from video_scribe.batch import BatchCollectionResult, BatchItemState
from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.export.report import ReportArtifact
from video_scribe.mcp import (
    MAX_MESSAGE_BYTES,
    SUPPORTED_PROTOCOL_VERSIONS,
    VideoScribeMCPServer,
)
from video_scribe.pipeline import PipelineResult, RevisionApplyResult, ScanResult
from video_scribe.recognition.openai_vlm import VLMHealthCheck
from video_scribe.revision import RevisionPlan, RevisionPlanSummary
from video_scribe.schemas.document_ir import MergedDocument
from video_scribe.schemas.export import ExportArtifact, ExportFormat, ExportResult
from video_scribe.schemas.pipeline import (
    InspectReport,
    JobManifest,
    JobStatus,
    StageName,
)
from video_scribe.schemas.video import MotionMode, ROIBox, VideoMeta


def _encode_ndjson(messages: list[dict[str, Any]]) -> bytes:
    return b"".join(
        (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        for msg in messages
    )


def _decode_ndjson(raw: bytes) -> list[dict[str, Any]]:
    lines = [line for line in raw.decode("utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _encode_content_length(messages: list[dict[str, Any]]) -> bytes:
    chunks: list[bytes] = []
    for msg in messages:
        body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        chunks.append(header + body)
    return b"".join(chunks)


def _decode_content_length(raw: bytes) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    pos = 0
    while pos < len(raw):
        sep = raw.find(b"\r\n\r\n", pos)
        assert sep != -1, f"Missing LSP header terminator at offset {pos}"
        header_text = raw[pos:sep].decode("ascii")
        headers = {}
        for line in header_text.split("\r\n"):
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
        length = int(headers["content-length"])
        body_start = sep + 4
        body_end = body_start + length
        assert body_end <= len(raw), "Truncated Content-Length body"
        frames.append(json.loads(raw[body_start:body_end].decode("utf-8")))
        pos = body_end
    return frames


def _dummy_meta(path: str = "demo.mp4", codec: str = "h264") -> VideoMeta:
    return VideoMeta(
        path=path,
        duration_sec=10.0,
        fps=30.0,
        avg_fps=30.0,
        width=1280,
        height=720,
        codec=codec,
        file_size_bytes=1024,
        sha256_head="deadbeef",
    )


def _dummy_manifest(job_id: str = "job_1", work_dir: Path | None = None) -> JobManifest:
    return JobManifest(
        job_id=job_id,
        video_meta=_dummy_meta(str(work_dir or "demo.mp4")),
        requested_mode=MotionMode.AUTO,
        detected_mode=MotionMode.PAGE_FLIP,
        current_stage=StageName.DONE,
        status=JobStatus.COMPLETED,
        total_keyframes=2,
        total_batches=1,
        completed_batches=1,
        created_at="2026-11-29T00:00:00Z",
        updated_at="2026-11-29T00:01:00Z",
    )


@dataclass
class _MockPipeline:
    config: AppConfig
    work_root: Path
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = field(default_factory=list)
    noisy_stdout: bool = False
    raise_error: Exception | None = None

    def inspect(
        self,
        video_path: Path,
        *,
        roi_preview_path: Path | None = None,
    ) -> InspectReport:
        self.calls.append(("inspect", (video_path,), {"roi_preview_path": roi_preview_path}))
        if self.noisy_stdout:
            print("NOISY STDOUT FROM INSPECT")
        if self.raise_error is not None:
            raise self.raise_error
        return InspectReport(
            video_meta=_dummy_meta(str(video_path)),
            roi=ROIBox(x=0, y=0, width=1280, height=720),
            detected_mode=MotionMode.PAGE_FLIP,
            estimated_keyframes=3,
            estimated_batches=1,
            estimated_prompt_tokens=1500,
            roi_preview_path=str(roi_preview_path) if roi_preview_path else None,
        )

    def scan(
        self,
        video_path: Path,
        *,
        job_id: str | None = None,
        mode: MotionMode = MotionMode.AUTO,
        work_dir: Path | None = None,
    ) -> ScanResult:
        self.calls.append(
            ("scan", (video_path,), {"job_id": job_id, "mode": mode, "work_dir": work_dir})
        )
        jid = job_id or "job_scan_video"
        wd = work_dir or (self.work_root / jid)
        return ScanResult(
            job_id=jid,
            work_dir=wd,
            manifest=_dummy_manifest(jid),
            keyframes=[],
            plan_path=wd / "batches_plan.json",
        )

    def scan_images(
        self,
        inputs: list[Path],
        *,
        job_id: str | None = None,
        mode: MotionMode = MotionMode.PAGE_FLIP,
        sort_mode: str = "auto",
        recursive: bool = False,
        work_dir: Path | None = None,
        dedup_burst: bool | None = None,
        dewarp: str | None = None,
    ) -> ScanResult:
        self.calls.append(
            (
                "scan_images",
                (inputs,),
                {
                    "job_id": job_id,
                    "mode": mode,
                    "sort_mode": sort_mode,
                    "recursive": recursive,
                    "work_dir": work_dir,
                    "dedup_burst": dedup_burst,
                    "dewarp": dewarp,
                },
            )
        )
        jid = job_id or "job_scan_images"
        wd = work_dir or (self.work_root / jid)
        return ScanResult(
            job_id=jid,
            work_dir=wd,
            manifest=_dummy_manifest(jid),
            keyframes=[],
            plan_path=wd / "batches_plan.json",
        )

    def extract(
        self,
        video_path: Path,
        *,
        job_id: str | None = None,
        mode: MotionMode = MotionMode.AUTO,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        photo_enhance: str | None = None,
    ) -> PipelineResult:
        self.calls.append(
            (
                "extract",
                (video_path,),
                {
                    "job_id": job_id,
                    "mode": mode,
                    "work_dir": work_dir,
                    "output_dir": output_dir,
                    "photo_enhance": photo_enhance,
                },
            )
        )
        jid = job_id or "job_extract_video"
        wd = work_dir or (self.work_root / jid)
        out = output_dir or (wd / "output")
        return PipelineResult(
            job_id=jid,
            work_dir=wd,
            manifest=_dummy_manifest(jid),
            keyframes=[],
            batches=[],
            document=MergedDocument(job_id=jid, source_video=str(video_path), blocks=[]),
            export_result=ExportResult(
                output_dir=str(out),
                artifacts=[
                    ExportArtifact(
                        format=ExportFormat.MARKDOWN,
                        path=str(out / "document.md"),
                        size_bytes=42,
                        engine="native",
                    )
                ],
                provenance_path=str(out / "provenance.json"),
            ),
        )

    def extract_images(
        self,
        inputs: list[Path],
        *,
        job_id: str | None = None,
        mode: MotionMode = MotionMode.PAGE_FLIP,
        sort_mode: str = "auto",
        recursive: bool = False,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        photo_enhance: str | None = None,
        dedup_burst: bool | None = None,
        dewarp: str | None = None,
    ) -> PipelineResult:
        self.calls.append(
            (
                "extract_images",
                (inputs,),
                {
                    "job_id": job_id,
                    "mode": mode,
                    "sort_mode": sort_mode,
                    "recursive": recursive,
                    "work_dir": work_dir,
                    "output_dir": output_dir,
                    "photo_enhance": photo_enhance,
                    "dedup_burst": dedup_burst,
                    "dewarp": dewarp,
                },
            )
        )
        jid = job_id or "job_extract_images"
        wd = work_dir or (self.work_root / jid)
        out = output_dir or (wd / "output")
        return PipelineResult(
            job_id=jid,
            work_dir=wd,
            manifest=_dummy_manifest(jid),
            keyframes=[],
            batches=[],
            document=MergedDocument(job_id=jid, source_video=str(inputs[0]), blocks=[]),
            export_result=ExportResult(output_dir=str(out), artifacts=[]),
        )

    def batch_extract(
        self,
        input_dir: Path,
        *,
        collection_id: str | None = None,
        title: str | None = None,
        recursive: bool = False,
        mode: MotionMode = MotionMode.AUTO,
        sort_mode: str = "auto",
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        export_options: Any = None,
        photo_enhance: str | None = None,
        dedup_burst: bool | None = None,
        dewarp: str | None = None,
        subtitles: str = "off",
        asr_model: str | None = None,
        include_toc: bool = True,
        generate_report: bool = True,
        report_locale: str = "zh",
        continue_on_error: bool = False,
    ) -> BatchCollectionResult:
        self.calls.append(
            (
                "batch_extract",
                (input_dir,),
                {
                    "collection_id": collection_id,
                    "title": title,
                    "recursive": recursive,
                    "mode": mode,
                    "sort_mode": sort_mode,
                    "work_dir": work_dir,
                    "output_dir": output_dir,
                    "export_options": export_options,
                    "photo_enhance": photo_enhance,
                    "dedup_burst": dedup_burst,
                    "dewarp": dewarp,
                    "subtitles": subtitles,
                    "asr_model": asr_model,
                    "include_toc": include_toc,
                    "generate_report": generate_report,
                    "report_locale": report_locale,
                    "continue_on_error": continue_on_error,
                },
            )
        )
        cid = collection_id or "batch_demo"
        wd = work_dir or (self.work_root / cid)
        out = output_dir or (wd / "output")
        return BatchCollectionResult(
            collection_id=cid,
            title=title or "Demo Collection",
            root_dir=input_dir,
            work_dir=wd,
            output_dir=out,
            manifest_path=wd / "batch_manifest.json",
            provenance_path=out / "collection_provenance.json",
            items=[
                BatchItemState(
                    item_id="item_0",
                    child_job_id="ch0_1234",
                    index=0,
                    kind="video",
                    rel_path="01.mp4",
                    source_path=str(input_dir / "01.mp4"),
                    chapter_title="01",
                    source_fingerprint="abc",
                    extract_options_fingerprint="def",
                    status="done",
                    keyframe_count=2,
                    block_count=3,
                )
            ],
            document=MergedDocument(job_id=cid, source_video=str(input_dir), blocks=[]),
            export_result=ExportResult(output_dir=str(out), artifacts=[]),
            report_artifact=(
                ReportArtifact(
                    path=out / "inspection_report.html",
                    size_bytes=512,
                    keyframe_count=2,
                    block_count=3,
                    seam_count=0,
                    warning_count=0,
                )
                if generate_report
                else None
            ),
            warnings=[],
        )

    def generate_report(
        self,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        embed_keyframes: bool = False,
        locale: str = "zh",
    ) -> ReportArtifact:
        self.calls.append(
            (
                "generate_report",
                (job_id,),
                {
                    "work_dir": work_dir,
                    "output_dir": output_dir,
                    "embed_keyframes": embed_keyframes,
                    "locale": locale,
                },
            )
        )
        wd = work_dir or (self.work_root / (job_id or "job_1"))
        out = output_dir or (wd / "output")
        return ReportArtifact(
            path=out / "inspection_report.html",
            size_bytes=1024,
            keyframe_count=2,
            block_count=4,
            seam_count=1,
            warning_count=0,
            embedded_keyframes=embed_keyframes,
        )

    def plan_revision(
        self,
        review_path: str | Path | None = None,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
    ) -> RevisionPlan:
        self.calls.append(
            (
                "plan_revision",
                (review_path, job_id),
                {"work_dir": work_dir},
            )
        )
        wd = work_dir or (self.work_root / (job_id or "job_1"))
        return RevisionPlan(
            schema="video-scribe-revision-plan/1.0",
            job_id=job_id or wd.name,
            work_dir=str(wd),
            review_path=str(review_path or (wd / "review.json")),
            generated_at="2026-11-29T00:00:00Z",
            summary=RevisionPlanSummary(
                total_actionable=1,
                matched_blocks=1,
                missing_block_ids=[],
                affected_batches=["batch_000"],
            ),
            targets=[],
        )

    def apply_revision_patch(
        self,
        patch_source: Any,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        review_path: str | Path | None = None,
        export_options: Any = None,
        run_export: bool = True,
        generate_report: bool = True,
        report_locale: str = "zh",
    ) -> RevisionApplyResult:
        self.calls.append(
            (
                "apply_revision_patch",
                (patch_source, job_id),
                {
                    "work_dir": work_dir,
                    "output_dir": output_dir,
                    "review_path": review_path,
                    "export_options": export_options,
                    "run_export": run_export,
                    "generate_report": generate_report,
                    "report_locale": report_locale,
                },
            )
        )
        wd = work_dir or (self.work_root / (job_id or "job_1"))
        out = output_dir or (wd / "output")
        return RevisionApplyResult(
            job_id=job_id or wd.name,
            work_dir=wd,
            revision_id="rev_001",
            source="patch",
            applied_block_ids=["b1"],
            deleted_block_ids=[],
            recropped_block_ids=[],
            cached_block_ids=[],
            warnings=[],
            document=MergedDocument(job_id=job_id or wd.name, source_video="v.mp4", blocks=[]),
            history_path=wd / "revision_history.json",
            export_result=ExportResult(output_dir=str(out), artifacts=[]) if run_export else None,
            report_artifact=(
                ReportArtifact(
                    path=out / "inspection_report.html",
                    size_bytes=500,
                    keyframe_count=1,
                    block_count=1,
                    seam_count=0,
                    warning_count=0,
                )
                if generate_report
                else None
            ),
        )

    def revise_with_vlm(
        self,
        review_path: str | Path | None = None,
        job_id: str | None = None,
        *,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
        export_options: Any = None,
        run_export: bool = True,
        generate_report: bool = True,
        report_locale: str = "zh",
    ) -> RevisionApplyResult:
        self.calls.append(
            (
                "revise_with_vlm",
                (review_path, job_id),
                {
                    "work_dir": work_dir,
                    "output_dir": output_dir,
                    "export_options": export_options,
                    "run_export": run_export,
                    "generate_report": generate_report,
                    "report_locale": report_locale,
                },
            )
        )
        wd = work_dir or (self.work_root / (job_id or "job_1"))
        out = output_dir or (wd / "output")
        return RevisionApplyResult(
            job_id=job_id or wd.name,
            work_dir=wd,
            revision_id="rev_002",
            source="vlm",
            applied_block_ids=["b2"],
            deleted_block_ids=[],
            recropped_block_ids=[],
            cached_block_ids=["b3"],
            warnings=[],
            document=MergedDocument(job_id=job_id or wd.name, source_video="v.mp4", blocks=[]),
            history_path=wd / "revision_history.json",
            export_result=ExportResult(output_dir=str(out), artifacts=[]) if run_export else None,
            report_artifact=(
                ReportArtifact(
                    path=out / "inspection_report.html",
                    size_bytes=500,
                    keyframe_count=1,
                    block_count=1,
                    seam_count=0,
                    warning_count=0,
                )
                if generate_report
                else None
            ),
        )


def _run_stdio(
    messages: list[dict[str, Any]],
    *,
    framing: str = "ndjson",
    tmp_path: Path,
    allowed_roots: tuple[Path, ...] = (),
    config: AppConfig | None = None,
    noisy_stdout: bool = False,
    raise_error: Exception | None = None,
    vlm_checker: Any = None,
) -> tuple[list[dict[str, Any]], list[_MockPipeline], bytes]:
    created: list[_MockPipeline] = []

    def factory(cfg: AppConfig, *, work_root: Path, progress: Any = None) -> _MockPipeline:
        pipe = _MockPipeline(
            config=cfg,
            work_root=work_root,
            noisy_stdout=noisy_stdout,
            raise_error=raise_error,
        )
        created.append(pipe)
        return pipe

    raw_in = (
        _encode_content_length(messages)
        if framing == "content_length"
        else _encode_ndjson(messages)
    )
    stdin_buf = io.BytesIO(raw_in)
    stdout_buf = io.BytesIO()
    server = VideoScribeMCPServer(
        config=config,
        work_root=tmp_path / "work",
        output_root=tmp_path / "output",
        allowed_roots=allowed_roots,
        stdin_stream=stdin_buf,
        stdout_stream=stdout_buf,
        pipeline_factory=factory,
        vlm_checker=vlm_checker,
    )
    server.serve_forever()
    raw_out = stdout_buf.getvalue()
    decoded = (
        _decode_content_length(raw_out)
        if framing == "content_length"
        else _decode_ndjson(raw_out)
    )
    return decoded, created, raw_out


def test_stdio_ndjson_protocol_lifecycle_and_errors(tmp_path: Path) -> None:
    messages: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"},
        },
        {"jsonrpc": "2.0", "id": 5, "method": "nonexistent/method"},
    ]
    responses, _pipes, _raw = _run_stdio(messages, framing="ndjson", tmp_path=tmp_path)

    # notifications/initialized has no id -> silent (5 responses, not 6)
    assert [r["id"] for r in responses] == [1, 2, 3, 4, 5]
    assert responses[0]["result"]["protocolVersion"] == "2025-03-26"
    assert responses[0]["result"]["capabilities"] == {
        "tools": {"listChanged": False},
        "resources": {"listChanged": False},
    }
    assert responses[0]["result"]["serverInfo"] == {"name": "video-scribe", "version": __version__}
    assert SUPPORTED_PROTOCOL_VERSIONS == ("2025-03-26", "2024-11-05")
    assert responses[1]["result"] == {}

    tools = responses[2]["result"]["tools"]
    tool_names = [t["name"] for t in tools]
    assert tool_names == [
        "video_scribe_inspect",
        "video_scribe_scan",
        "video_scribe_extract",
        "video_scribe_batch_extract",
        "video_scribe_check_vlm",
        "video_scribe_report",
        "video_scribe_revise",
        "video_scribe_list_jobs",
    ]
    for tool in tools:
        assert tool["inputSchema"]["type"] == "object"
        assert isinstance(tool["description"], str) and tool["description"]

    # Unknown protocol version falls back to 2024-11-05
    assert responses[3]["result"]["protocolVersion"] == "2024-11-05"
    # Unknown method -> -32601
    assert responses[4]["error"]["code"] == -32601


def test_stdio_content_length_framing_and_malformed_json(tmp_path: Path) -> None:
    messages = [
        {
            "jsonrpc": "2.0",
            "id": "init-1",
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 9, "method": "ping"},
    ]
    responses, _pipes, raw_out = _run_stdio(
        messages, framing="content_length", tmp_path=tmp_path
    )
    assert raw_out.startswith(b"Content-Length:")
    assert [r["id"] for r in responses] == ["init-1", 9]
    assert responses[0]["result"]["protocolVersion"] == "2024-11-05"
    assert responses[1]["result"] == {}

    # Malformed JSON in both framings returns -32700 in matching framing
    bad_ndjson = b"{not valid json\n"
    out_nd = io.BytesIO()
    VideoScribeMCPServer(
        stdin_stream=io.BytesIO(bad_ndjson),
        stdout_stream=out_nd,
    ).serve_forever()
    nd_resps = _decode_ndjson(out_nd.getvalue())
    assert len(nd_resps) == 1
    assert nd_resps[0]["error"]["code"] == -32700

    bad_body = b"{broken"
    bad_cl = f"Content-Length: {len(bad_body)}\r\n\r\n".encode("ascii") + bad_body
    out_cl = io.BytesIO()
    VideoScribeMCPServer(
        stdin_stream=io.BytesIO(bad_cl),
        stdout_stream=out_cl,
    ).serve_forever()
    cl_resps = _decode_content_length(out_cl.getvalue())
    assert len(cl_resps) == 1
    assert cl_resps[0]["error"]["code"] == -32700


def test_oversized_frames_rejected_without_oom(tmp_path: Path) -> None:
    # 1. Content-Length > MAX_MESSAGE_BYTES (do not even need 16 MiB in stream)
    oversized_cl = f"Content-Length: {MAX_MESSAGE_BYTES + 1024}\r\n\r\nshort".encode("ascii")
    out_cl = io.BytesIO()
    VideoScribeMCPServer(
        stdin_stream=io.BytesIO(oversized_cl),
        stdout_stream=out_cl,
    ).serve_forever()
    cl_resps = _decode_content_length(out_cl.getvalue())
    assert len(cl_resps) == 1
    assert cl_resps[0]["error"]["code"] == -32600

    # 2. Oversized ndjson line (> MAX_MESSAGE_BYTES) followed by a valid ping
    ping = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode("utf-8") + b"\n"
    oversized_line = b'{"jsonrpc":"2.0","id":1,"x":"' + (b"a" * (MAX_MESSAGE_BYTES + 16)) + b'"}\n'
    out_nd = io.BytesIO()
    VideoScribeMCPServer(
        stdin_stream=io.BytesIO(oversized_line + ping),
        stdout_stream=out_nd,
    ).serve_forever()
    nd_resps = _decode_ndjson(out_nd.getvalue())
    assert len(nd_resps) == 2
    assert nd_resps[0]["error"]["code"] == -32600
    assert nd_resps[1] == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_all_eight_tools_signature_alignment(tmp_path: Path) -> None:
    inputs_dir = tmp_path / "inputs"
    inputs_dir.mkdir()
    video_file = inputs_dir / "lecture.mp4"
    video_file.write_bytes(b"fake")
    photos_dir = inputs_dir / "photos"
    photos_dir.mkdir()
    (photos_dir / "01.png").write_bytes(b"png")
    roi_preview = tmp_path / "roi.png"
    custom_out = tmp_path / "custom_out"

    # Pre-seed an existing job dir for report and revise, plus a batch collection
    work_root = tmp_path / "work"
    job_dir = work_root / "job_existing"
    job_dir.mkdir(parents=True)
    (job_dir / "manifest.json").write_text(
        json.dumps(_dummy_manifest("job_existing").model_dump(mode="json")),
        encoding="utf-8",
    )
    (job_dir / "merged_document.json").write_text("{}", encoding="utf-8")
    patch_file = tmp_path / "patch.json"
    patch_file.write_text(json.dumps({"job_id": "job_existing", "edits": []}), encoding="utf-8")
    review_file = tmp_path / "review.json"
    review_file.write_text(json.dumps({"job_id": "job_existing", "items": []}), encoding="utf-8")

    # Pre-seed _uploads, hidden dir, and batch_manifest job for list_jobs
    (work_root / "_uploads").mkdir()
    (work_root / ".hidden").mkdir()
    batch_dir = work_root / "batch_01"
    batch_dir.mkdir()
    (batch_dir / "batch_manifest.json").write_text(
        json.dumps(
            {
                "collection_id": "batch_01",
                "title": "Course Pack",
                "status": "completed",
                "updated_at": "2026-11-29T01:00:00Z",
                "items": [{"item_id": "a"}, {"item_id": "b"}],
            }
        ),
        encoding="utf-8",
    )

    checker_calls: list[tuple[RecognitionConfig, float]] = []

    def fake_checker(rec: RecognitionConfig, *, timeout_sec: float = 10.0) -> VLMHealthCheck:
        checker_calls.append((rec, timeout_sec))
        return VLMHealthCheck(
            provider=rec.provider,
            base_url=rec.base_url,
            model=rec.model,
            is_local=True,
            configured=True,
            reachable=True,
            model_found=True,
            available_models=[rec.model],
            latency_ms=12.5,
            error=None,
            hint=None,
        )

    messages: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_inspect",
                "arguments": {
                    "video_path": str(video_file),
                    "roi_preview_path": str(roi_preview),
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_scan",
                "arguments": {
                    "source_path": str(photos_dir),
                    "job_id": "scan_img_1",
                    "mode": "page",
                    "sort": "exif",
                    "recursive": True,
                    "dedup_burst": True,
                    "dewarp": "on",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_scan",
                "arguments": {
                    "source_path": str(video_file),
                    "job_id": "scan_vid_1",
                    "mode": "scroll",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_extract",
                "arguments": {
                    "source_path": str(video_file),
                    "job_id": "ext_vid_1",
                    "output_dir": str(custom_out),
                    "mode": "auto",
                    "formats": ["md", "docx"],
                    "enhance": "on",
                    "provider": "ollama",
                    "model": "qwen2.5vl:7b",
                    "generate_report": True,
                    "lang": "en",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_extract",
                "arguments": {
                    "source_path": str(photos_dir),
                    "job_id": "ext_img_1",
                    "sort": "natural",
                    "recursive": True,
                    "dedup_burst": False,
                    "dewarp": "auto",
                    "generate_report": False,
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_batch_extract",
                "arguments": {
                    "input_dir": str(inputs_dir),
                    "job_id": "batch_custom",
                    "title": "My Course",
                    "output_dir": str(custom_out),
                    "recursive": True,
                    "mode": "page",
                    "sort": "mtime",
                    "formats": ["md"],
                    "enhance": "auto",
                    "dewarp": "off",
                    "dedup_burst": True,
                    "subtitles": "auto",
                    "asr_model": "whisper-1",
                    "include_toc": False,
                    "generate_report": True,
                    "lang": "en",
                    "continue_on_error": True,
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_check_vlm",
                "arguments": {"provider": "ollama", "timeout_sec": 5.5},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_report",
                "arguments": {
                    "job_id": "job_existing",
                    "embed_keyframes": True,
                    "lang": "en",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_revise",
                "arguments": {
                    "mode": "plan_only",
                    "job_id": "job_existing",
                    "review_path": str(review_file),
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_revise",
                "arguments": {
                    "mode": "apply_patch",
                    "job_id": "job_existing",
                    "patch_path": str(patch_file),
                    "review_path": str(review_file),
                    "formats": ["md"],
                    "lang": "en",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_revise",
                "arguments": {
                    "mode": "vlm",
                    "job_id": "job_existing",
                    "review_path": str(review_file),
                    "no_export": True,
                    "no_report": True,
                    "provider": "ollama",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_list_jobs",
                "arguments": {},
            },
        },
    ]

    responses, pipes, _raw = _run_stdio(
        messages,
        tmp_path=tmp_path,
        vlm_checker=fake_checker,
    )
    assert len(responses) == 12
    for resp in responses:
        assert resp["result"]["isError"] is False, resp

    # 1. inspect: NO mode argument!
    inspect_call = pipes[0].calls[0]
    assert inspect_call[0] == "inspect"
    assert "mode" not in inspect_call[2]
    assert inspect_call[2]["roi_preview_path"] == roi_preview.resolve()

    # 2. scan_images: sort -> sort_mode
    scan_img_call = pipes[1].calls[0]
    assert scan_img_call[0] == "scan_images"
    assert scan_img_call[2]["sort_mode"] == "exif"
    assert scan_img_call[2]["recursive"] is True
    assert scan_img_call[2]["dedup_burst"] is True
    assert scan_img_call[2]["dewarp"] == "on"

    # 3. scan (video)
    scan_vid_call = pipes[2].calls[0]
    assert scan_vid_call[0] == "scan"
    assert scan_vid_call[2]["mode"] == MotionMode.SCROLL

    # 4. extract (video) + generate_report(locale="en")
    assert [c[0] for c in pipes[3].calls] == ["extract", "generate_report"]
    assert pipes[3].config.recognition.provider == "ollama"
    assert [f.value for f in pipes[3].config.export.formats] == ["md", "docx"]
    assert pipes[3].calls[1][2]["locale"] == "en"

    # 5. extract_images without report
    assert [c[0] for c in pipes[4].calls] == ["extract_images"]
    assert pipes[4].calls[0][2]["sort_mode"] == "natural"
    assert pipes[4].calls[0][2]["dedup_burst"] is False
    assert pipes[4].calls[0][2]["dewarp"] == "auto"

    # 6. batch_extract: sort -> sort_mode, lang -> report_locale
    batch_call = pipes[5].calls[0]
    assert batch_call[0] == "batch_extract"
    assert batch_call[2]["collection_id"] == "batch_custom"
    assert batch_call[2]["sort_mode"] == "mtime"
    assert batch_call[2]["report_locale"] == "en"
    assert batch_call[2]["subtitles"] == "auto"
    assert batch_call[2]["asr_model"] == "whisper-1"
    assert batch_call[2]["include_toc"] is False
    assert batch_call[2]["continue_on_error"] is True

    # 7. check_vlm: ollama preset applied, no api_key leaked
    assert len(checker_calls) == 1
    assert checker_calls[0][0].provider == "ollama"
    assert checker_calls[0][0].base_url == "http://127.0.0.1:11434/v1"
    assert checker_calls[0][1] == 5.5
    vlm_payload = json.loads(responses[6]["result"]["content"][0]["text"])
    assert "api_key" not in vlm_payload
    assert vlm_payload["ok"] is True

    # 8. report
    rep_call = pipes[6].calls[0]
    assert rep_call[0] == "generate_report"
    assert rep_call[2]["embed_keyframes"] is True
    assert rep_call[2]["locale"] == "en"

    # 9-11. revise: plan_only / apply_patch / vlm
    assert pipes[7].calls[0][0] == "plan_revision"
    assert pipes[8].calls[0][0] == "apply_revision_patch"
    assert pipes[9].calls[0][0] == "revise_with_vlm"
    assert pipes[9].calls[0][2]["run_export"] is False
    assert pipes[9].calls[0][2]["generate_report"] is False
    assert pipes[9].config.recognition.provider == "ollama"

    # 12. list_jobs: skips _uploads/.hidden, sees manifest.json + batch_manifest.json, NO state.db!
    list_payload = json.loads(responses[11]["result"]["content"][0]["text"])
    listed_ids = {j["job_id"]: j for j in list_payload["jobs"]}
    assert set(listed_ids) == {"job_existing", "batch_01"}
    assert listed_ids["job_existing"]["source_kind"] == "video"
    assert listed_ids["batch_01"]["source_kind"] == "batch_collection"
    assert listed_ids["batch_01"]["item_count"] == 2
    assert not (job_dir / "state.db").exists()
    assert not (batch_dir / "state.db").exists()


def test_allowed_roots_and_job_id_traversal_blocked(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_video = outside / "secret.mp4"
    outside_video.write_bytes(b"mp4")
    allowed_video = allowed / "ok.mp4"
    allowed_video.write_bytes(b"mp4")

    messages: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_inspect",
                "arguments": {"video_path": str(outside_video)},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_inspect",
                "arguments": {
                    "video_path": str(allowed_video),
                    "roi_preview_path": str(outside / "roi.png"),
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_batch_extract",
                "arguments": {"input_dir": str(outside)},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_list_jobs",
                "arguments": {"work_root": str(outside)},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_scan",
                "arguments": {"source_path": str(allowed_video), "job_id": "../escape"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_report",
                "arguments": {"job_id": "C:drive_rel"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_revise",
                "arguments": {
                    "mode": "plan_only",
                    "work_dir": str(outside / "job"),
                    "review_path": str(outside / "review.json"),
                },
            },
        },
    ]

    responses, pipes, _raw = _run_stdio(
        messages, tmp_path=tmp_path, allowed_roots=(allowed,)
    )
    assert len(pipes) == 0
    for idx in (0, 1, 2, 3, 6):
        assert responses[idx]["result"]["isError"] is True
        err_obj = json.loads(responses[idx]["result"]["content"][0]["text"])
        assert "path_outside_allowed_roots" in err_obj["error"]
    for idx in (4, 5):
        assert responses[idx]["result"]["isError"] is True
        err_obj = json.loads(responses[idx]["result"]["content"][0]["text"])
        assert "Unsafe job id" in err_obj["error"]


def test_report_missing_job_and_revise_batch_collection_guard(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    batch_dir = work_root / "batch_only"
    batch_dir.mkdir(parents=True)
    (batch_dir / "batch_manifest.json").write_text(
        json.dumps({"collection_id": "batch_only", "items": []}),
        encoding="utf-8",
    )

    messages: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_report",
                "arguments": {"job_id": "does_not_exist"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_revise",
                "arguments": {"mode": "plan_only", "job_id": "batch_only"},
            },
        },
    ]

    responses, pipes, _raw = _run_stdio(messages, tmp_path=tmp_path)
    assert len(pipes) == 0
    assert not (work_root / "does_not_exist").exists()
    assert not (work_root / "does_not_exist" / "state.db").exists()

    assert responses[0]["result"]["isError"] is True
    assert "does not exist" in json.loads(responses[0]["result"]["content"][0]["text"])["error"]

    assert responses[1]["result"]["isError"] is True
    err_rev = json.loads(responses[1]["result"]["content"][0]["text"])["error"]
    assert "batch_collection_revision_unsupported" in err_rev


def test_redirect_stdout_traps_prints_and_redacts_secrets(tmp_path: Path) -> None:
    video_file = tmp_path / "demo.mp4"
    video_file.write_bytes(b"mp4")
    secret = "sk-super-secret-token-123456"
    cfg = AppConfig(
        recognition=RecognitionConfig(api_key=secret),
    )

    # 1. Noisy print() inside inspect must NOT pollute stdout JSON-RPC stream
    resp_ok, _pipes, raw_ok = _run_stdio(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "video_scribe_inspect",
                    "arguments": {"video_path": str(video_file)},
                },
            }
        ],
        tmp_path=tmp_path,
        config=cfg,
        noisy_stdout=True,
    )
    assert b"NOISY STDOUT" not in raw_ok
    assert resp_ok[0]["result"]["isError"] is False

    # 2. Exception containing api_key and Bearer token is redacted without crashing loop
    resp_err, _pipes2, raw_err = _run_stdio(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "video_scribe_inspect",
                    "arguments": {"video_path": str(video_file)},
                },
            },
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ],
        tmp_path=tmp_path,
        config=cfg,
        raise_error=RuntimeError(f"auth failed with {secret} and Bearer other-tok-999"),
    )
    assert secret.encode("utf-8") not in raw_err
    assert b"other-tok-999" not in raw_err
    assert resp_err[0]["result"]["isError"] is True
    err_text = json.loads(resp_err[0]["result"]["content"][0]["text"])["error"]
    assert "[REDACTED]" in err_text
    assert resp_err[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}
