"""Deterministic synthetic screen-recording fixtures rendered with Pillow + FFmpeg."""

from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

_BG = (250, 250, 248)
_INK = (28, 30, 34)
_MUTED = (110, 116, 124)
_ACCENT = (28, 92, 168)
_CODE_BG = (238, 240, 243)
_HEADER_BG = (231, 234, 239)
_STDERR_CAP = 64 * 1024


def _font(size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - Pillow < 10.1
        return ImageFont.load_default()


def _even(value: int) -> int:
    rounded = max(16, int(value))
    return rounded if rounded % 2 == 0 else rounded - 1


def _draw_wrapped(
    draw: ImageDraw.ImageDraw,
    text: str,
    x: int,
    y: int,
    max_width: int,
    font: ImageFont.FreeTypeFont,
    *,
    fill: tuple[int, int, int] = _INK,
    line_height: int = 24,
    max_bottom: int | None = None,
) -> int:
    words = text.split()
    line = ""
    for word in words:
        candidate = f"{line} {word}".strip()
        if draw.textlength(candidate, font=font) <= max_width or not line:
            line = candidate
            continue
        draw.text((x, y), line, font=font, fill=fill)
        y += line_height
        line = word
        if max_bottom is not None and y > max_bottom:
            return y
    if line:
        draw.text((x, y), line, font=font, fill=fill)
        y += line_height
    return y


def _render_page(width: int, height: int, page_index: int, total_pages: int) -> Image.Image:
    dark_band = page_index % 2 == 0
    band = (27, 62, 132) if dark_band else (246, 202, 96)
    band_fg = (255, 255, 255) if dark_band else (32, 34, 40)
    image = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(image)
    margin = int(width * 0.07)
    band_height = max(56, int(height * 0.14))
    draw.rectangle((0, 0, width, band_height), fill=band)
    draw.text(
        (margin, int(band_height * 0.22)),
        f"Section {page_index + 1}: Deterministic Screen Content",
        font=_font(max(18, int(height * 0.062))),
        fill=band_fg,
    )
    draw.text(
        (margin, int(band_height * 0.68)),
        f"PAGE_MARKER_{page_index + 1} · page {page_index + 1} of {total_pages}",
        font=_font(max(12, int(height * 0.028))),
        fill=band_fg,
    )

    body_font = _font(max(13, int(height * 0.034)))
    y = band_height + int(height * 0.03)
    has_panel = page_index % 2 == 0
    text_right = int(width * 0.53) if has_panel else width - margin
    body = (
        f"Page marker PAGE_MARKER_{page_index + 1}. This synthetic recording exercises "
        "page-flip detection, sticky chrome suppression, and deterministic overlapping block "
        "stitching across consecutive keyframes. Each page repeats the document structure "
        "while changing the readable content so extraction can verify ordering and coverage."
    )
    y = _draw_wrapped(
        draw,
        body,
        margin,
        y,
        text_right - margin,
        body_font,
        line_height=int(height * 0.048),
        max_bottom=int(height * 0.60),
    )

    if has_panel:
        panel_left = int(width * 0.57)
        panel_top = band_height + int(height * 0.035)
        panel_right = width - margin
        panel_bottom = int(height * 0.63)
        draw.rectangle(
            (panel_left, panel_top, panel_right, panel_bottom),
            fill=(236, 241, 247),
            outline=(120, 132, 148),
            width=2,
        )
        draw.text(
            (panel_left + 12, panel_top + 8),
            f"Figure {page_index + 1}: flow",
            font=_font(max(12, int(height * 0.026))),
            fill=(45, 55, 70),
        )
        box_height = max(26, (panel_bottom - panel_top - 70) // 3)
        center_x = (panel_left + panel_right) // 2
        for box_index in range(3):
            top = panel_top + 34 + box_index * (box_height + 16)
            draw.rounded_rectangle(
                (panel_left + 18, top, panel_right - 18, top + box_height),
                radius=6,
                fill=[(208, 224, 244), (244, 226, 202), (214, 240, 220)][box_index],
                outline=(96, 108, 124),
                width=2,
            )
            draw.text(
                (panel_left + 28, top + 6),
                f"Node {box_index + 1} · stable",
                font=_font(max(11, int(height * 0.024))),
                fill=(36, 44, 56),
            )
            if box_index < 2:
                draw.line(
                    (center_x, top + box_height, center_x, top + box_height + 16),
                    fill=(80, 92, 108),
                    width=2,
                )
    else:
        callout_top = y + int(height * 0.02)
        draw.rectangle(
            (margin, callout_top, width - margin, callout_top + int(height * 0.12)),
            fill=(252, 242, 214),
            outline=(196, 160, 74),
            width=2,
        )
        draw.text(
            (margin + 14, callout_top + 10),
            f"Callout on page {page_index + 1}: layout alternates between pages.",
            font=_font(max(12, int(height * 0.028))),
            fill=(92, 66, 18),
        )

    bottom_top = int(height * 0.68)
    if page_index % 2 == 0:
        headers = ["Metric", "Value", "Note"]
        rows = [
            ["Page", str(page_index + 1), "unique marker"],
            ["Rows", str(2 + page_index), "synthetic"],
            ["Checksum", f"0x{(page_index + 1) * 7919:06x}", "deterministic"],
        ]
        column_width = (width - 2 * margin) // 3
        row_height = max(24, int(height * 0.055))
        for row_index, row in enumerate([headers, *rows]):
            top = bottom_top + row_index * row_height
            for column_index, cell in enumerate(row):
                left = margin + column_index * column_width
                draw.rectangle(
                    (left, top, left + column_width, top + row_height),
                    outline=(150, 155, 162),
                    fill=(240, 242, 245) if row_index == 0 else (255, 255, 255),
                )
                draw.text(
                    (left + 8, top + 5),
                    cell,
                    font=_font(max(11, int(height * 0.026))),
                    fill=_INK,
                )
    else:
        code_height = max(70, int(height * 0.20))
        draw.rectangle(
            (margin, bottom_top, width - margin, bottom_top + code_height),
            fill=_CODE_BG,
            outline=(205, 209, 214),
            width=2,
        )
        code_lines = [
            f"def page_{page_index + 1}_handler(request):",
            f"    payload = {{'page': {page_index + 1}, 'stable': True}}",
            "    return render(payload)",
        ]
        code_font = _font(max(10, int(height * 0.025)))
        for line_index, line in enumerate(code_lines):
            draw.text(
                (margin + 14, bottom_top + 10 + line_index * int(height * 0.036)),
                line,
                font=code_font,
                fill=(45, 80, 130),
            )

    draw.text(
        (margin, height - int(height * 0.045)),
        f"PAGE_MARKER_{page_index + 1} · END OF PAGE",
        font=_font(max(11, int(height * 0.024))),
        fill=_MUTED,
    )
    return image


def _render_tall_document(width: int, total_height: int) -> Image.Image:
    image = Image.new("RGB", (width, total_height), _BG)
    draw = ImageDraw.Draw(image)
    margin = int(width * 0.08)
    body_font = _font(19)
    section_height = 360
    section_index = 0
    y = 32
    while y < total_height - 60:
        section_index += 1
        draw.text(
            (margin, y),
            f"Scroll Section {section_index}",
            font=_font(30),
            fill=_INK,
        )
        body = (
            f"SCROLL_MARKER_{section_index}. Scrolling content is synthesized with stable "
            "line spacing so FFT phase correlation can estimate vertical displacement and "
            "the synthetic recorder can verify overlap retention and duplicate suppression."
        )
        y = _draw_wrapped(
            draw,
            body,
            margin,
            y + 52,
            width - 2 * margin,
            body_font,
            line_height=26,
            max_bottom=y + section_height - 80,
        )
        draw.rectangle(
            (margin, y + 12, width - margin, y + 14),
            fill=(190, 196, 204),
        )
        y += section_height
    draw.text(
        (margin, total_height - 40),
        "END OF SCROLL DOCUMENT",
        font=_font(16),
        fill=_MUTED,
    )
    return image


def _compose_scroll_frame(
    tall: Image.Image,
    offset: int,
    viewport_w: int,
    viewport_h: int,
    *,
    include_sticky_header: bool,
    include_scrollbar: bool,
) -> Image.Image:
    max_offset = max(0, tall.height - viewport_h)
    offset = max(0, min(max_offset, int(offset)))
    canvas = Image.new("RGB", (viewport_w, viewport_h), _BG)
    view = tall.crop((0, offset, viewport_w, offset + viewport_h))
    canvas.paste(view, (0, 0))
    draw = ImageDraw.Draw(canvas)

    if include_sticky_header:
        draw.rectangle((0, 0, viewport_w, 38), fill=_HEADER_BG)
        draw.text((16, 9), "Sticky Header · Document Viewer", font=_font(16), fill=_INK)
        draw.line((0, 38, viewport_w, 38), fill=(190, 196, 204))

    if include_scrollbar:
        track_left = viewport_w - 22
        draw.rectangle((track_left, 0, viewport_w, viewport_h), fill=(235, 237, 240))
        thumb_height = max(40, int(viewport_h * viewport_h / max(tall.height, viewport_h)))
        travel = max(1, viewport_h - thumb_height)
        thumb_top = int(travel * offset / max_offset) if max_offset else 0
        draw.rounded_rectangle(
            (track_left + 4, thumb_top, viewport_w - 4, thumb_top + thumb_height),
            radius=6,
            fill=(150, 156, 164),
        )
    return canvas


def _draw_cursor(image: Image.Image, frame_index: int) -> None:
    width, height = image.size
    x = 40 + (frame_index * 37) % max(1, width - 160)
    y = 70 + (frame_index * 53) % max(1, height - 140)
    draw = ImageDraw.Draw(image)
    points = [
        (x, y),
        (x, y + 18),
        (x + 5, y + 13),
        (x + 9, y + 21),
        (x + 13, y + 19),
        (x + 9, y + 11),
    ]
    draw.polygon(points, fill=(15, 15, 18), outline=(255, 255, 255))


def _draw_clock(image: Image.Image, frame_index: int, fps: int) -> None:
    total_seconds = 12 * 3600 + 30 * 60 + frame_index // max(1, fps)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    text = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    draw = ImageDraw.Draw(image)
    width, _height = image.size
    draw.rectangle((width - 96, 8, width - 8, 32), fill=(255, 255, 255))
    draw.text((width - 90, 11), text, font=_font(14), fill=_MUTED)


def _drain_stderr(proc: subprocess.Popen[bytes], collected: list[bytes]) -> None:
    stream = proc.stderr
    if stream is None:
        return
    total = 0
    while True:
        chunk = stream.read(4096)
        if not chunk:
            break
        if total < _STDERR_CAP:
            collected.append(chunk)
            total += len(chunk)


def _encode_with(
    frames: list[Image.Image],
    output_path: Path,
    fps: int,
    codec_args: list[str],
) -> None:
    width, height = frames[0].size
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        "-an",
        *codec_args,
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    proc = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        shell=False,
    )
    collected: list[bytes] = []
    thread = threading.Thread(
        target=_drain_stderr,
        args=(proc, collected),
        name="synthetic-video-stderr",
        daemon=True,
    )
    thread.start()
    try:
        assert proc.stdin is not None
        for frame in frames:
            proc.stdin.write(frame.convert("RGB").tobytes())
        proc.stdin.close()
        return_code = proc.wait(timeout=300)
    finally:
        if proc.poll() is None:
            proc.kill()
        thread.join(timeout=5.0)
    if return_code != 0:
        detail = b"".join(collected).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Synthetic fixture encoding failed: {detail[-2000:]}")


def _encode_frames(frames: list[Image.Image], output_path: Path, fps: int) -> None:
    if not frames:
        raise ValueError("Cannot encode an empty frame list")
    executable = shutil.which("ffmpeg")
    if executable is None:
        raise RuntimeError("ffmpeg executable not found on PATH")
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        _encode_with(
            frames,
            output,
            fps,
            ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "28"],
        )
    except RuntimeError:
        _encode_with(frames, output, fps, ["-c:v", "mpeg4", "-q:v", "4"])


def generate_page_flip_video(
    output_path: Path,
    pages: int = 4,
    width: int = 960,
    height: int = 540,
    fps: int = 6,
    include_cursor_noise: bool = True,
    include_clock: bool = True,
) -> Path:
    """Generate a deterministic page-flipping screen-recording fixture."""
    if pages <= 0:
        raise ValueError("pages must be strictly positive")
    width, height = _even(width), _even(height)
    page_images = [_render_page(width, height, index, pages) for index in range(pages)]
    hold = max(2, int(round(fps * 1.0)))
    frames: list[Image.Image] = []
    for page_index in range(pages):
        for _hold_index in range(hold):
            frame = page_images[page_index].copy()
            frame_index = len(frames)
            if include_cursor_noise:
                _draw_cursor(frame, frame_index)
            if include_clock:
                _draw_clock(frame, frame_index, fps)
            frames.append(frame)
    _encode_frames(frames, Path(output_path), fps)
    return Path(output_path)


def generate_scroll_video(
    output_path: Path,
    total_height: int = 2400,
    viewport_w: int = 960,
    viewport_h: int = 540,
    fps: int = 6,
    include_sticky_header: bool = True,
    include_scrollbar: bool = True,
    include_backtrack: bool = False,
    duration_sec: float = 5.0,
) -> Path:
    """Generate a deterministic smooth-scrolling fixture with optional backtrack."""
    viewport_w, viewport_h = _even(viewport_w), _even(viewport_h)
    total_height = max(viewport_h + 120, int(total_height))
    tall = _render_tall_document(viewport_w, total_height)
    max_offset = total_height - viewport_h
    frame_count = max(12, int(round(fps * max(duration_sec, 1.0))))

    offsets: list[float] = []
    if include_backtrack:
        down_end = max(2, int(frame_count * 0.50))
        up_end = max(down_end + 2, int(frame_count * 0.70))
        for index in range(down_end):
            offsets.append(max_offset * 0.70 * index / max(1, down_end - 1))
        for index in range(down_end, up_end):
            progress = (index - down_end + 1) / max(1, up_end - down_end)
            offsets.append(max_offset * (0.70 - 0.15 * progress))
        for index in range(up_end, frame_count):
            progress = (index - up_end + 1) / max(1, frame_count - up_end)
            offsets.append(max_offset * (0.55 + 0.45 * progress))
    else:
        offsets = [max_offset * index / max(1, frame_count - 1) for index in range(frame_count)]

    frames: list[Image.Image] = []
    for offset in offsets:
        frames.append(
            _compose_scroll_frame(
                tall,
                int(round(offset)),
                viewport_w,
                viewport_h,
                include_sticky_header=include_sticky_header,
                include_scrollbar=include_scrollbar,
            )
        )
    _encode_frames(frames, Path(output_path), fps)
    return Path(output_path)


def generate_hybrid_video(
    output_path: Path,
    pages: int = 2,
    width: int = 960,
    height: int = 540,
    fps: int = 6,
    scroll_total_height: int = 1800,
    scroll_seconds: float = 3.0,
    include_cursor_noise: bool = True,
    include_clock: bool = True,
    include_sticky_header: bool = True,
    include_scrollbar: bool = True,
) -> Path:
    """Generate a fixture that page-flips, scrolls, then page-flips again."""
    width, height = _even(width), _even(height)
    frames: list[Image.Image] = []
    hold = max(2, int(round(fps * 0.8)))
    page_images = [_render_page(width, height, index, pages + 1) for index in range(pages)]

    def _append_page(page: Image.Image) -> None:
        for _hold_index in range(hold):
            frame = page.copy()
            frame_index = len(frames)
            if include_cursor_noise:
                _draw_cursor(frame, frame_index)
            if include_clock:
                _draw_clock(frame, frame_index, fps)
            frames.append(frame)

    for page in page_images:
        _append_page(page)

    total_height = max(height + 200, int(scroll_total_height))
    tall = _render_tall_document(width, total_height)
    scroll_frames = max(6, int(round(fps * max(scroll_seconds, 1.0))))
    max_offset = total_height - height
    for index in range(scroll_frames):
        offset = int(round(max_offset * index / max(1, scroll_frames - 1)))
        frame = _compose_scroll_frame(
            tall,
            offset,
            width,
            height,
            include_sticky_header=include_sticky_header,
            include_scrollbar=include_scrollbar,
        )
        frame_index = len(frames)
        if include_cursor_noise:
            _draw_cursor(frame, frame_index)
        if include_clock:
            _draw_clock(frame, frame_index, fps)
        frames.append(frame)

    final_page = _render_page(width, height, pages, pages + 1)
    _append_page(final_page)
    _encode_frames(frames, Path(output_path), fps)
    return Path(output_path)
