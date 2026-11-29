"""Unit and real-FFmpeg tests for Phase 11.2 (HEIC lazy registration & 4K batch capture)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from video_scribe.config import IngestConfig
from video_scribe.ingest import extractor as extractor_module
from video_scribe.ingest import images as images_module
from video_scribe.ingest import stream as stream_module
from video_scribe.ingest.extractor import extract_keyframes
from video_scribe.ingest.images import _register_heif_if_needed
from video_scribe.ingest.stream import capture_full_res_frame, capture_full_res_frames_batch
from video_scribe.schemas.video import FrameTriggerKind, MotionMode, ROIBox, VideoMeta
from video_scribe.state.store import JobStore


def _make_testsrc_mp4(target: Path, *, duration_sec: float = 4.0, fps: int = 10) -> Path:
    """Create a real synthetic MP4 with frame-accurate timecode overlays via FFmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:  # pragma: no cover - environment invariant
        pytest.skip("ffmpeg not available on PATH")
    target.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=320x240:rate={fps}:duration={duration_sec}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-g",
        str(fps),
        str(target),
    ]
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, shell=False, timeout=60
    )
    assert res.returncode == 0, res.stderr.decode("utf-8", errors="replace")
    return target


class TestHeicLazyRegistration:
    def test_caches_module_identity_and_raises_when_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(images_module, "_REGISTERED_HEIF_MODULE", None)

        calls_a = {"count": 0}
        mod_a = types.ModuleType("pillow_heif")

        def _reg_a() -> None:
            calls_a["count"] += 1

        mod_a.register_heif_opener = _reg_a  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "pillow_heif", mod_a)

        _register_heif_if_needed([Path("a.heic"), Path("b.HEIF")])
        _register_heif_if_needed([Path("c.HEIC")])
        assert calls_a["count"] == 1

        # A distinct module object triggers one fresh registration for that identity.
        calls_b = {"count": 0}
        mod_b = types.ModuleType("pillow_heif")

        def _reg_b() -> None:
            calls_b["count"] += 1

        mod_b.register_heif_opener = _reg_b  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "pillow_heif", mod_b)
        _register_heif_if_needed([Path("d.heic")])
        assert calls_b["count"] == 1

        # Setting sys.modules["pillow_heif"] = None still triggers ImportError immediately.
        monkeypatch.setitem(sys.modules, "pillow_heif", None)
        with pytest.raises(RuntimeError) as exc_info:
            _register_heif_if_needed([Path("e.heic")])
        msg = str(exc_info.value)
        assert "video-scribe[heic]" in msg
        assert "pillow-heif" in msg

    def test_failed_registration_does_not_poison_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(images_module, "_REGISTERED_HEIF_MODULE", None)
        attempts = {"count": 0}
        flaky_mod = types.ModuleType("pillow_heif")

        def _flaky_reg() -> None:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise OSError("transient opener error")

        flaky_mod.register_heif_opener = _flaky_reg  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "pillow_heif", flaky_mod)

        with pytest.raises(OSError, match="transient opener error"):
            _register_heif_if_needed([Path("retry.heic")])
        assert images_module._REGISTERED_HEIF_MODULE is None

        _register_heif_if_needed([Path("retry.heic")])
        assert attempts["count"] == 2
        assert images_module._REGISTERED_HEIF_MODULE is flaky_mod

    def test_non_heif_inputs_never_import_pillow_heif(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(images_module, "_REGISTERED_HEIF_MODULE", None)
        monkeypatch.setitem(sys.modules, "pillow_heif", None)
        _register_heif_if_needed([Path("page_1.png"), Path("page_2.jpg"), Path("page_3.webp")])


@pytest.fixture(scope="module")
def sample_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _make_testsrc_mp4(tmp_path_factory.mktemp("batch_media") / "testsrc.mp4")


class TestCaptureFullResFramesBatch:
    def test_validation_and_empty_items(self, tmp_path: Path) -> None:
        video = tmp_path / "unused.mp4"
        assert capture_full_res_frames_batch(video, []) == []
        with pytest.raises(ValueError, match="image_format"):
            capture_full_res_frames_batch(video, [], image_format="bmp")
        with pytest.raises(ValueError, match="chunk_size"):
            capture_full_res_frames_batch(video, [], chunk_size=1)
        with pytest.raises(ValueError, match="max_chunk_span_sec"):
            capture_full_res_frames_batch(video, [], max_chunk_span_sec=0.0)
        with pytest.raises(ValueError, match="max_avg_gap_sec"):
            capture_full_res_frames_batch(video, [], max_avg_gap_sec=-1.0)
        with pytest.raises(ValueError, match="max_step_gap_sec"):
            capture_full_res_frames_batch(video, [], max_step_gap_sec=0.0)
        with pytest.raises(ValueError, match="non-negative"):
            capture_full_res_frames_batch(video, [(-0.1, tmp_path / "a.png")])

    def test_real_ffmpeg_batch_matches_single_frame_with_fewer_subprocesses(
        self,
        sample_video: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        timestamps = [0.2, 0.6, 1.0, 1.5, 2.1, 2.7, 3.2]
        batch_dir = tmp_path / "batch"
        single_dir = tmp_path / "single"
        items = [(ts, batch_dir / f"kf_{idx:05d}.png") for idx, ts in enumerate(timestamps)]

        real_run = subprocess.run
        ffmpeg_calls: list[list[str]] = []

        def _spy_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            ffmpeg_calls.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(stream_module.subprocess, "run", _spy_run)
        sizes = capture_full_res_frames_batch(sample_video, items)

        assert len(sizes) == len(timestamps)
        assert len(ffmpeg_calls) == 1
        assert len(ffmpeg_calls) < len(items)
        assert not list(batch_dir.glob(".batch_grab_*"))

        for idx, ts in enumerate(timestamps):
            single_path = single_dir / f"kf_{idx:05d}.png"
            single_size = capture_full_res_frame(sample_video, ts, single_path)
            assert sizes[idx] == single_size == (320, 240)
            with Image.open(items[idx][1]) as b_img, Image.open(single_path) as s_img:
                assert b_img.size == s_img.size
                diff = np.abs(
                    np.asarray(b_img, dtype=np.int16) - np.asarray(s_img, dtype=np.int16)
                )
                assert float(diff.mean()) < 1.0

        # Also verify ROI crop batching matches single-frame ROI crop.
        roi = ROIBox(x=40, y=30, width=160, height=120)
        crop_dir = tmp_path / "crop_batch"
        crop_items = [
            (ts, crop_dir / f"crop_{idx:05d}.png") for idx, ts in enumerate(timestamps[:4])
        ]
        crop_sizes = capture_full_res_frames_batch(sample_video, crop_items, roi_crop=roi)
        assert crop_sizes == [(160, 120)] * 4
        single_crop = tmp_path / "single_crop.png"
        assert capture_full_res_frame(sample_video, timestamps[2], single_crop, roi_crop=roi) == (
            160,
            120,
        )
        with Image.open(crop_items[2][1]) as b_crop, Image.open(single_crop) as s_crop:
            diff_crop = np.abs(
                np.asarray(b_crop, dtype=np.int16) - np.asarray(s_crop, dtype=np.int16)
            )
            assert float(diff_crop.mean()) < 1.0

    def test_chunk_splitting_rules(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorded_batches: list[list[float]] = []
        single_calls: list[float] = []

        def _fake_batch_run(
            cmd: list[str], *_args: Any, **_kwargs: Any
        ) -> subprocess.CompletedProcess[bytes]:
            out_pattern = Path(cmd[-1])
            out_dir = out_pattern.parent
            select_arg = cmd[cmd.index("-vf") + 1]
            assert "isnan(prev_t)" in select_arg
            # Each target frame has exactly one lt(prev_t, ...) clause.
            n_frames = select_arg.count("lt(prev_t,")
            # Extract first term r_0 and relative targets.
            recorded_batches.append([float(cmd[cmd.index("-ss") + 1]), float(n_frames)])
            for i in range(1, n_frames + 1):
                Image.new("RGB", (64, 48), (i * 10, 20, 30)).save(out_dir / f"{i:05d}.png")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _fake_single(
            _video_path: Path,
            timestamp_sec: float,
            output_path: Path,
            **_kwargs: Any,
        ) -> tuple[int, int]:
            single_calls.append(timestamp_sec)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (64, 48), (99, 99, 99)).save(output_path)
            return (64, 48)

        monkeypatch.setattr(stream_module, "_ffmpeg_executable", lambda: "ffmpeg")
        monkeypatch.setattr(stream_module.subprocess, "run", _fake_batch_run)
        monkeypatch.setattr(stream_module, "capture_full_res_frame", _fake_single)

        video = tmp_path / "dummy.mp4"

        # 1. Split by chunk_size=3 -> [0.0..0.4], [0.6..1.0], [1.2] (trailing single).
        recorded_batches.clear()
        single_calls.clear()
        items_chunk = [(i * 0.2, tmp_path / "c" / f"{i}.png") for i in range(7)]
        res = capture_full_res_frames_batch(video, items_chunk, chunk_size=3)
        assert res == [(64, 48)] * 7
        assert [int(b[1]) for b in recorded_batches] == [3, 3]
        assert single_calls == [pytest.approx(1.2)]

        # 2. Isolated trailing frame after step gap -> [0.0..0.8] in 1 batch, 90.0 single.
        recorded_batches.clear()
        single_calls.clear()
        items_tail = [
            (t, tmp_path / "t" / f"{i}.png")
            for i, t in enumerate([0.0, 0.2, 0.4, 0.6, 0.8, 90.0])
        ]
        res = capture_full_res_frames_batch(video, items_tail, max_step_gap_sec=30.0)
        assert res == [(64, 48)] * 6
        assert [int(b[1]) for b in recorded_batches] == [5]
        assert single_calls == [90.0]

        # 3. Split by max_chunk_span_sec=1.0 -> [0.2, 0.8], [1.4, 2.0].
        recorded_batches.clear()
        single_calls.clear()
        items_span = [(t, tmp_path / "s" / f"{i}.png") for i, t in enumerate([0.2, 0.8, 1.4, 2.0])]
        res = capture_full_res_frames_batch(video, items_span, max_chunk_span_sec=1.0)
        assert res == [(64, 48)] * 4
        assert [int(b[1]) for b in recorded_batches] == [2, 2]
        assert single_calls == []

        # 4. Split on non-increasing timestamps -> [0.2, 0.6], [0.6, 1.0], [0.4].
        recorded_batches.clear()
        single_calls.clear()
        items_noninc = [
            (t, tmp_path / "n" / f"{i}.png") for i, t in enumerate([0.2, 0.6, 0.6, 1.0, 0.4])
        ]
        res = capture_full_res_frames_batch(video, items_noninc)
        assert res == [(64, 48)] * 5
        assert [int(b[1]) for b in recorded_batches] == [2, 2]
        assert single_calls == [0.4]

        # 5. Split on max_avg_gap_sec -> [0.0, 20.0] has avg gap 20 > 15 -> 2 single frames.
        recorded_batches.clear()
        single_calls.clear()
        items_avg = [(t, tmp_path / "a" / f"{i}.png") for i, t in enumerate([0.0, 20.0])]
        res = capture_full_res_frames_batch(
            video, items_avg, max_step_gap_sec=30.0, max_avg_gap_sec=15.0
        )
        assert res == [(64, 48)] * 2
        assert recorded_batches == []
        assert single_calls == [0.0, 20.0]

    @pytest.mark.parametrize(
        "failure_mode",
        ["nonzero_exit", "timeout", "wrong_frame_count", "corrupted_image"],
    )
    def test_batch_fallback_delivers_all_frames_and_cleans_temp_dirs(
        self,
        failure_mode: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        out_dir = tmp_path / f"out_{failure_mode}"
        items = [(0.5 + i * 0.3, out_dir / f"kf_{i:05d}.png") for i in range(4)]
        fallback_calls: list[tuple[float, Path]] = []

        def _failing_batch_run(
            cmd: list[str], *_args: Any, **_kwargs: Any
        ) -> subprocess.CompletedProcess[bytes]:
            batch_tmp = Path(cmd[-1]).parent
            if failure_mode == "nonzero_exit":
                return subprocess.CompletedProcess(cmd, 1, b"", b"Unrecognized option 'fps_mode'")
            if failure_mode == "timeout":
                raise subprocess.TimeoutExpired(cmd, 300.0)
            if failure_mode == "wrong_frame_count":
                for i in range(1, len(items)):  # Write 1 fewer frame than expected (EOF).
                    Image.new("RGB", (80, 60), (i * 20, 40, 60)).save(batch_tmp / f"{i:05d}.png")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            # corrupted_image
            for i in range(1, len(items) + 1):
                target = batch_tmp / f"{i:05d}.png"
                if i == 2:
                    target.write_bytes(b"corrupted-not-a-png")
                else:
                    Image.new("RGB", (80, 60), (i * 20, 40, 60)).save(target)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _fallback_single(
            _video_path: Path,
            timestamp_sec: float,
            output_path: Path,
            **_kwargs: Any,
        ) -> tuple[int, int]:
            fallback_calls.append((timestamp_sec, output_path))
            output_path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (80, 60), (123, 45, 67)).save(output_path)
            return (80, 60)

        monkeypatch.setattr(stream_module, "_ffmpeg_executable", lambda: "ffmpeg")
        monkeypatch.setattr(stream_module.subprocess, "run", _failing_batch_run)
        monkeypatch.setattr(stream_module, "capture_full_res_frame", _fallback_single)

        sizes = capture_full_res_frames_batch(tmp_path / "v.mp4", items)
        assert sizes == [(80, 60)] * 4
        assert [ts for ts, _p in fallback_calls] == [ts for ts, _p in items]
        assert not list(out_dir.glob(".batch_grab_*"))
        for _ts, p in items:
            with Image.open(p) as im:
                assert im.size == (80, 60)


class TestExtractorBatchDelegation:
    @dataclass
    class _FakeCandidate:
        timestamp_sec: float
        trigger_kind: FrameTriggerKind = FrameTriggerKind.PAGE_FLIP
        sharpness: float = 42.0
        scroll_dy_from_prev: float = 0.0
        virtual_y: float = 0.0
        overlap_ratio_est: float = 0.0
        dhash_hex: str = "abcd"

    def _run_extractor_with_count(
        self,
        *,
        candidate_count: int,
        min_frames: int,
        chunk_size: int,
        crop_to_roi: bool,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[list[Any], list[str]]:
        calls: list[str] = []
        meta = VideoMeta(
            path=str(tmp_path / "v.mp4"),
            duration_sec=5.0,
            width=320,
            height=240,
            fps=10.0,
            avg_fps=10.0,
        )
        roi = ROIBox(x=10, y=10, width=200, height=150, confidence=1.0)
        candidates = [
            self._FakeCandidate(timestamp_sec=0.2 + i * 0.4) for i in range(candidate_count)
        ]

        class _FakeDetector:
            detected_mode = MotionMode.PAGE_FLIP

            def __init__(self, **_kwargs: Any) -> None:
                self._emitted = False

            def process_frame(self, _idx: int, _ts: float, _frame: np.ndarray) -> list[Any]:
                if not self._emitted:
                    self._emitted = True
                    return list(candidates)
                return []

            def flush(self) -> list[Any]:
                return []

            def export_checkpoint(self, *, segment_index: int) -> Any:
                from video_scribe.schemas.video import DetectorCheckpoint

                return DetectorCheckpoint(
                    segment_index=segment_index,
                    detected_mode=MotionMode.PAGE_FLIP,
                )

        def _fake_stream(*_args: Any, **_kwargs: Any):
            yield 0, 0.0, np.zeros((120, 160), dtype=np.uint8)

        def _fake_batch(
            _video: Path,
            items: list[tuple[float, Path]],
            *,
            roi_crop: ROIBox | None = None,
            image_format: str = "png",
            chunk_size: int = 24,
        ) -> list[tuple[int, int]]:
            calls.append(
                f"batch:{len(items)}:chunk={chunk_size}:"
                f"fmt={image_format}:roi={roi_crop is not None}"
            )
            out: list[tuple[int, int]] = []
            size = (roi_crop.width, roi_crop.height) if roi_crop is not None else (320, 240)
            for _ts, dest in items:
                dest.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", size, (255, 255, 255)).save(dest)
                out.append(size)
            return out

        def _fake_single(
            _video: Path,
            _ts: float,
            dest: Path,
            *,
            roi_crop: ROIBox | None = None,
            image_format: str = "png",
        ) -> tuple[int, int]:
            calls.append(f"single:fmt={image_format}:roi={roi_crop is not None}")
            size = (roi_crop.width, roi_crop.height) if roi_crop is not None else (320, 240)
            dest.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", size, (255, 255, 255)).save(dest)
            return size

        monkeypatch.setattr(extractor_module, "stream_gray_frames", _fake_stream)
        monkeypatch.setattr(extractor_module, "capture_full_res_frames_batch", _fake_batch)
        monkeypatch.setattr(extractor_module, "capture_full_res_frame", _fake_single)

        store = JobStore(tmp_path / f"work_{candidate_count}")
        cfg = IngestConfig(
            batch_capture_min_frames=min_frames,
            batch_capture_chunk_size=chunk_size,
            crop_keyframes_to_roi=crop_to_roi,
        )
        outcome = extract_keyframes(
            tmp_path / "v.mp4",
            tmp_path / f"work_{candidate_count}",
            store,
            config=cfg,
            meta=meta,
            roi=roi,
            requested_mode=MotionMode.PAGE_FLIP,
            detector_factory=_FakeDetector,
        )
        return outcome.keyframes, calls

    def test_extract_keyframes_uses_batch_at_or_above_threshold_and_single_below(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        kfs_batch, batch_calls = self._run_extractor_with_count(
            candidate_count=6,
            min_frames=6,
            chunk_size=12,
            crop_to_roi=True,
            tmp_path=tmp_path,
            monkeypatch=monkeypatch,
        )
        assert batch_calls == ["batch:6:chunk=12:fmt=png:roi=True"]
        assert [kf.frame_id for kf in kfs_batch] == [f"kf_{i:05d}" for i in range(6)]
        assert all((kf.width, kf.height) == (200, 150) for kf in kfs_batch)

        kfs_single, single_calls = self._run_extractor_with_count(
            candidate_count=5,
            min_frames=6,
            chunk_size=12,
            crop_to_roi=False,
            tmp_path=tmp_path,
            monkeypatch=monkeypatch,
        )
        assert single_calls == ["single:fmt=png:roi=False"] * 5
        assert [kf.frame_id for kf in kfs_single] == [f"kf_{i:05d}" for i in range(5)]
        assert all((kf.width, kf.height) == (320, 240) for kf in kfs_single)
