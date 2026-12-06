from __future__ import annotations

import array
import hashlib
import json
import math
import re
import shutil
import subprocess
import wave
from fractions import Fraction
from pathlib import Path

from boti.editing import caption_lines, caption_phrases, clean_text, text_width, wrap_title


def run(args: list[str], *, cwd: Path | None = None, timeout=3600) -> subprocess.CompletedProcess:
    result = subprocess.run(args, cwd=cwd, capture_output=True, timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError(f"{Path(args[0]).name}: {result.stderr.decode(errors='replace')[-1800:]}")
    return result


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def probe(path: Path) -> dict:
    return json.loads(
        run(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)], timeout=60
        ).stdout
    )


def duration(path: Path) -> float:
    return float(probe(path)["format"]["duration"])


def validate_output(
    path: Path,
    expected: float | None = None,
    min_length: float = 20,
    max_length: float = 60,
    size: tuple[int, int] | None = None,
) -> dict:
    """size: the exact export size required; None accepts any configured export size."""
    from boti.video import ALLOWED_OUTPUTS

    info = probe(path)
    video = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    audio = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    if not video or not audio:
        raise ValueError("Videoja duhet të ketë pamje dhe audio")
    allowed = {tuple(size)} if size else ALLOWED_OUTPUTS
    if (video["width"], video["height"]) not in allowed or (video["codec_name"], audio["codec_name"]) != (
        "h264",
        "aac",
    ):
        wanted = " ose ".join(f"{w}×{h}" for w, h in sorted(allowed))
        raise ValueError(f"Formati duhet të jetë {wanted} H.264/AAC")
    length = float(info["format"]["duration"])
    try:
        fps = float(Fraction(video.get("avg_frame_rate") or "0"))
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError("Videoja nuk ka framerate të vlefshëm") from exc
    if not 23 <= fps <= 60 or video.get("pix_fmt") != "yuv420p":
        raise ValueError("Videoja duhet të jetë 23–60 FPS me pikselë yuv420p")
    if int(audio.get("sample_rate", 0)) > 48000 or audio.get("channels", 0) not in (1, 2):
        raise ValueError("Audioja duhet të jetë mono/stereo, deri në 48 kHz")
    if not min_length - 0.2 <= length <= max_length + 0.5 or (
        expected is not None and abs(length - expected) > 0.6
    ):
        raise ValueError("Kohëzgjatja e rezultatit nuk përputhet me segmentin")
    run(["ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"], timeout=300)
    return {
        "duration": length,
        "width": video["width"],
        "height": video["height"],
        "size": path.stat().st_size,
    }


def extract_audio(source: Path, destination: Path):
    temp = destination.with_name(destination.stem + ".part.wav")
    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(temp),
        ]
    )
    temp.replace(destination)


def audio_slice(source: Path, destination: Path, start: float, length: float):
    temp = destination.with_name(destination.stem + ".part.wav")
    with wave.open(str(source), "rb") as src, wave.open(str(temp), "wb") as dst:
        dst.setparams(src.getparams())
        src.setpos(min(src.getnframes(), int(start * src.getframerate())))
        dst.writeframes(src.readframes(int(length * src.getframerate())))
    temp.replace(destination)


def make_proxy(source: Path, destination: Path, start: float, length: float):
    temp = destination.with_name(destination.stem + ".part.mp4")
    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            str(start),
            "-i",
            str(source),
            "-t",
            str(length),
            "-vf",
            "scale=640:-2,fps=12",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "28",
            "-movflags",
            "+faststart",
            str(temp),
        ]
    )
    temp.replace(destination)


def cut_segment(source: Path, destination: Path, start: float, length: float):
    # Accurate decoding at the boundary preserves the hook. Only this selected segment crosses the LAN.
    encode_segment(["-ss", str(start), "-i", str(source)], "0:a:0", destination, length)


REMOTE_PREROLL = 12.0  # Longer than one HLS segment on Kick/Twitch.


def cut_remote(streams: list[dict], destination: Path, start: float, length: float):
    """Cut a clip straight from the provider: only the HLS/DASH pieces covering it are fetched.

    streams: the chosen format, or separate video then audio formats, each with url/http_headers.
    """
    seek = max(0.0, start - REMOTE_PREROLL)
    inputs = []
    for stream in streams:
        if stream["url"].startswith(("https://", "http://")):
            headers = "".join(f"{k}: {v}\r\n" for k, v in (stream.get("http_headers") or {}).items())
            # A stalled CDN must fail the attempt (and be retried later), not hang the pipeline.
            inputs += ["-rw_timeout", "30000000", *(["-headers", headers] if headers else [])]
        # HLS seeking can land on the segment after the requested time, silently dropping the
        # clip's first seconds. Seek a little earlier and discard the pre-roll while decoding.
        inputs += ["-ss", f"{seek:.3f}", "-i", stream["url"]]
    encode_segment(
        inputs,
        "1:a:0" if len(streams) > 1 else "0:a:0",
        destination,
        length,
        timeout=int(240 + 6 * length),
        skip=start - seek,
    )


def encode_segment(
    inputs: list[str], audio: str, destination: Path, length: float, timeout=3600, skip: float = 0
):
    temp = destination.with_name(destination.stem + ".part.mp4")
    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            *inputs,
            *(["-ss", f"{skip:.3f}"] if skip else []),
            "-t",
            str(length),
            "-map",
            "0:v:0",
            "-map",
            audio,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "16",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(temp),
        ],
        timeout=timeout,
    )
    temp.replace(destination)


def energy_peaks(audio: Path) -> list[dict]:
    peaks = []
    with wave.open(str(audio), "rb") as handle:
        if handle.getsampwidth() != 2 or handle.getnchannels() != 1:
            return []
        second = 0
        while data := handle.readframes(handle.getframerate()):
            values = array.array("h", data)
            rms = math.sqrt(sum(x * x for x in values) / max(1, len(values))) / 32768
            peaks.append({"second": second, "energy": round(rms, 4)})
            second += 1
    return sorted(sorted(peaks, key=lambda p: p["energy"], reverse=True)[:12], key=lambda p: p["second"])


def scene_changes(video: Path) -> list[float]:
    result = run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "info",
            "-i",
            str(video),
            "-vf",
            "select='gt(scene,0.25)',showinfo",
            "-an",
            "-f",
            "null",
            "-",
        ],
        timeout=600,
    )
    return [
        float(value) for value in re.findall(r"pts_time:([\d.]+)", result.stderr.decode(errors="replace"))
    ][:80]


def storyboard(
    video: Path,
    destination: Path,
    start: float,
    end: float,
    count=6,
    portrait=False,
    timestamps=None,
    caption_position=None,
):
    from PIL import Image, ImageDraw

    times = (
        timestamps
        if timestamps is not None
        else [start + (end - start) * (i + 0.5) / count for i in range(count)]
    )
    count = len(times)
    width, height = (540, 200) if caption_position else (360, 640) if portrait else (320, 180)
    columns = 2 if caption_position else 3
    canvas = Image.new(
        "RGB", (width * columns, (height + 24) * ((count + columns - 1) // columns)), "#132a4a"
    )
    draw = ImageDraw.Draw(canvas)
    for index, second in enumerate(times):
        frame = destination.with_name(f"frame-{index}.jpg")
        run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                str(second),
                "-i",
                str(video),
                "-frames:v",
                "1",
                "-vf",
                (
                    f"crop=iw:ih*400/1920:0:ih*{1920 - (650 if caption_position == 'middle' else 340) - 300}/1920,"
                    if caption_position
                    else ""
                )
                + f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2",
                str(frame),
            ],
            timeout=60,
        )
        x, y = (index % columns) * width, (index // columns) * (height + 24)
        with Image.open(frame) as image:
            canvas.paste(image, (x, y))
        draw.text((x + 8, y + height + 4), f"{second:.1f}s", fill="white")
        frame.unlink(missing_ok=True)
    canvas.save(destination, quality=85)


def _ass_time(seconds: float) -> str:
    cents = max(0, round(seconds * 100))
    return f"{cents // 360000}:{cents // 6000 % 60:02}:{cents // 100 % 60:02}.{cents % 100:02}"


# Safe areas on the 1080×1920 design canvas (scaled to the export size): platform buttons cover
# the far right and the bottom fifth.
_ANCHOR = {"top_left": 7, "top": 8, "top_right": 9, "bottom_left": 1, "bottom": 2, "bottom_right": 3}
_MARK_TOP, _MARK_BOTTOM, _MARK_SIDE = 150, 230, 60


def captions_ass(
    segments: list[dict], destination: Path, length: float, style="plain", overlays=None, editing=None
):
    """Spoken captions plus the campaign's burned-in text: watermark for the whole clip, hook at the start."""
    overlays = overlays or {}
    from boti.styles import ACCENTS, EditStyle

    editing = EditStyle.model_validate(editing or {})
    base_font = 70 if editing.caption_size == "large" else 62
    margin = 650 if editing.caption_position == "middle" else 340
    accent = ACCENTS[editing.caption_color]
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
ScaledBorderAndShadow: yes
WrapStyle: 2
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,62,&H00FFFFFF,&H0000FFFF,&H00131620,&H80000000,-1,0,0,0,100,100,0,0,1,4,1,2,95,95,340,1
Style: Mark,Arial,38,&H30FFFFFF,&H30FFFFFF,&H60000000,&H80000000,-1,0,0,0,100,100,1,0,1,2,0,9,60,60,150,1
Style: Hook,Arial,70,&H00FFFFFF,&H00FFFFFF,&H00131620,&HA0000000,-1,0,0,0,100,100,0,0,3,14,0,8,70,70,270,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    header = header.replace("Default,Arial,62,", f"Default,Arial,{base_font},").replace(
        ",95,95,340,1", f",95,95,{margin},1"
    )
    if editing.title_enabled:
        title_font = 82 if editing.title_size == "large" else 70
        title_margin = overlays.get("title_margin", 270)
        border = "3,14,0" if editing.title_appearance == "box" else "1,5,2"
        header = header.replace(
            "Hook,Arial,70,&H00FFFFFF,&H00FFFFFF,&H00131620,&HA0000000,-1,0,0,0,100,100,0,0,3,14,0,8,70,70,270,1",
            f"Hook,Arial,{title_font},&H00FFFFFF,&H00FFFFFF,&H00131620,&HA0000000,-1,0,0,0,100,100,0,0,{border},8,95,95,{title_margin},1",
        )
    lines = [header]
    if editing.progress_bar:
        lines.append(
            f"Dialogue: 0,{_ass_time(0)},{_ass_time(length)},Default,,0,0,0,,"
            + rf"{{\an7\pos(0,1904)\p1\bord0\shad0\1c&H{accent}&"
            + rf"\clip(0,1904,0,1912)\t(0,{round(length * 1000)},\clip(0,1904,1080,1912))}}"
            + "m 0 0 l 1080 0 1080 8 0 8\n"
        )
    mark = clean_text(overlays.get("watermark_text") or "")
    if mark:
        position = overlays.get("watermark_position") or "top_right"
        margin = _MARK_TOP if position.startswith("top") else _MARK_BOTTOM
        lines.append(
            f"Dialogue: 1,{_ass_time(0)},{_ass_time(length)},Mark,,{_MARK_SIDE},{_MARK_SIDE},{margin},,"
            rf"{{\an{_ANCHOR.get(position, 9)}}}{mark}" + "\n"
        )
    pro_title = editing.title_enabled and editing.required_revision >= 3
    hook = wrap_title(
        overlays.get("hook") or "",
        width=32 if pro_title else 22,
        rows=3 if pro_title or not editing.title_enabled else 2,
    )
    if hook:
        title_end = (
            length
            if editing.title_enabled and editing.title_full
            else min(editing.title_seconds if editing.title_enabled else 3.5, length)
        )
        title_tags = r"{\fad(160,240)}" if editing.title_enabled else r"{\fad(0,250)}"
        if editing.title_enabled:
            longest = max(text_width(line) for line in hook)
            font = min(title_font, max(12, int(title_font * 22 / max(22, longest))))
            title_tags += rf"{{\fs{font}}}"
        lines.append(
            f"Dialogue: 2,{_ass_time(0)},{_ass_time(title_end)},Hook,,0,0,0,,"
            + title_tags
            + r"\N".join(hook)
            + "\n"
        )
    for group in caption_phrases(segments, length) if overlays.get("captions", True) else []:
        rows = caption_lines(group)
        longest = max(text_width(" ".join(group[i]["word"] for i in row)) for row in rows)
        font = min(base_font, max(12, int(base_font * 26 / max(26, longest))))

        def emit(start, end, active=None):
            if _ass_time(start) == _ass_time(end):
                return
            text = r"\N".join(
                " ".join(
                    (rf"{{\c&H{accent}&}}" + group[i]["word"] + r"{\c&HFFFFFF&}")
                    if i == active
                    else group[i]["word"]
                    for i in row
                )
                for row in rows
            )
            if font != base_font:
                text = rf"{{\fs{font}}}" + text
            if editing.caption_motion == "pop":
                # Small scale change only; word start/end and the transcript stay unchanged.
                text = r"{\fscx96\fscy96\t(0,100,\fscx100\fscy100)}" + text
            lines.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Default,,0,0,0,,{text}\n")

        if style == "highlight" and all(word["timed"] for word in group):
            cursor = group[0]["start"]
            for index, word in enumerate(group):
                if word["start"] > cursor:
                    emit(cursor, word["start"])
                emit(word["start"], word["end"], index)
                cursor = word["end"]
        else:
            emit(group[0]["start"], group[-1]["end"])
    destination.write_text("".join(lines), encoding="utf-8-sig")


def logo_overlay(position: str, k: float = 1.0) -> str:
    """k: export width / 1080, so the logo keeps the same safe-area margins at every size."""
    side, top, bottom = (round(value * k) for value in (_MARK_SIDE, _MARK_TOP, _MARK_BOTTOM))
    x = {"left": str(side), "right": f"W-w-{side}"}.get(position.rsplit("_", 1)[-1], "(W-w)/2")
    y = str(top) if position.startswith("top") else f"H-h-{bottom}"
    return f"overlay={x}:{y}"


# Rumble below the voice range goes, then a light, adaptive noise-floor reduction (6 dB, only
# below -45 dB) that leaves voices, music and game sound untouched. Same length, no resampling.
VOICE_CLEANUP = "highpass=f=70:poles=2,afftdn=nr=6:nf=-45:tn=1"


def loudness_filter(source: Path, length: float, prefix: str = "") -> tuple[str, dict]:
    """Measure first, normalize second. Preserve dynamics when linear gain is feasible.

    prefix: filters applied before normalisation; measured together so the gain stays exact."""
    target = (prefix + "," if prefix else "") + "loudnorm=I=-16:TP=-1.5:LRA=11"
    measurement = run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-i",
            str(source),
            "-t",
            str(length),
            "-map",
            "0:a:0",
            "-vn",
            "-af",
            target + ":print_format=json",
            "-f",
            "null",
            "-",
        ],
        timeout=300,
    )
    matches = re.findall(r'\{\s*"input_i".*?\}', measurement.stderr.decode(errors="replace"), re.S)
    if not matches:
        raise ValueError("FFmpeg nuk ktheu matjen e zërit")
    measured = json.loads(matches[-1])
    values = {
        key: float(measured[key])
        for key in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
    }
    if not all(math.isfinite(value) for value in values.values()):
        # Silence has -inf LUFS. Never pass non-finite values into a filter expression.
        return "anull", {"mode": "silent", "input_lufs": None}
    settings = ":".join(
        f"{name}={values[key]:.4f}"
        for name, key in (
            ("measured_I", "input_i"),
            ("measured_TP", "input_tp"),
            ("measured_LRA", "input_lra"),
            ("measured_thresh", "input_thresh"),
            ("offset", "target_offset"),
        )
    )
    linear = values["input_lra"] <= 11 and values["input_tp"] + (-16 - values["input_i"]) <= -1.5
    return target + ":" + settings + ":linear=true", {
        "mode": "two_pass_linear" if linear else "two_pass_dynamic",
        "input_lufs": values["input_i"],
        "input_peak_db": values["input_tp"],
        "target_lufs": -16,
        "target_peak_db": -1.5,
        **({"cleanup": prefix} if prefix else {}),
    }


def face_center(video: Path) -> float | None:
    try:
        import cv2
    except ImportError:
        return None
    detector = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    capture = cv2.VideoCapture(str(video))
    try:
        frames = capture.get(cv2.CAP_PROP_FRAME_COUNT)
        hits = []
        for portion in (0.08, 0.25, 0.42, 0.58, 0.75, 0.92):
            capture.set(cv2.CAP_PROP_POS_FRAMES, frames * portion)
            ok, frame = capture.read()
            if not ok:
                continue
            height, width = frame.shape[:2]
            small = cv2.resize(frame, (640, max(1, round(height * 640 / width))))
            faces = detector.detectMultiScale(
                cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), scaleFactor=1.1, minNeighbors=7, minSize=(45, 45)
            )
            if len(faces) == 1:
                x, _, w, _ = faces[0]
                hits.append(float((x + w / 2) / 640))
        if len(hits) >= 5 and max(hits) - min(hits) <= 0.15:
            return sorted(hits)[len(hits) // 2]
        return None
    finally:
        capture.release()


def find_webcam(video: Path, samples: int = 8) -> dict | None:
    """Locate a streamer's webcam overlay as frame fractions, or None when unsure.

    Any doubt returns None so the caller keeps the full-frame layout.
    """
    try:
        import cv2
    except ImportError:
        return None
    capture = cv2.VideoCapture(str(video))
    grays = []
    try:
        total = capture.get(cv2.CAP_PROP_FRAME_COUNT)
        for index in range(samples):
            capture.set(cv2.CAP_PROP_POS_FRAMES, total * (index + 0.5) / samples)
            ok, frame = capture.read()
            if ok:
                rows, columns = frame.shape[:2]
                small = cv2.resize(
                    frame, (640, max(2, round(rows * 640 / columns))), interpolation=cv2.INTER_AREA
                )
                grays.append(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY))
    finally:
        capture.release()
    if len(grays) < 4:
        return None
    detector = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    faces = [
        (index, x + w / 2, y + w / 2, float(w))
        for index, gray in enumerate(grays)
        for x, y, w, _ in detector.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=6, minSize=(18, 18))
    ]
    return webcam_box(grays, faces)


def webcam_box(grays: list, faces: list[tuple[int, float, float, float]]) -> dict | None:
    """Box around steady, living faces (frame, centre x, centre y, size) with persistent borders.

    A webcam is where real faces stay put (and move, unlike faces painted in game art) inside the
    largest rectangle whose four borders persist in every frame and whose pixels all keep changing.
    """
    import cv2
    import numpy as np

    height, width = grays[0].shape
    clusters: list[list[tuple[int, float, float, float]]] = []
    for face in faces:
        for cluster in clusters:
            _, cx, cy, size = cluster[0]
            if abs(face[1] - cx) < 0.8 * size and abs(face[2] - cy) < 0.8 * size:
                cluster.append(face)
                break
        else:
            clusters.append([face])

    def alive(cluster):
        _, cx, cy, size = cluster[0]
        x0, y0, side = int(max(0, cx - size / 2)), int(max(0, cy - size / 2)), int(size)
        crops = [gray[y0 : y0 + side, x0 : x0 + side].astype(np.int16) for gray in grays]
        return np.mean([np.abs(a - b).mean() for a, b in zip(crops, crops[1:], strict=False)]) >= 1.5

    steady = [c for c in clusters if len({f[0] for f in c}) >= max(2, 0.4 * len(grays)) and alive(c)]
    if not steady:
        return None
    faces = [face for cluster in steady for face in cluster]
    size = float(np.median([face[3] for face in faces]))
    left, right = min(f[1] for f in faces), max(f[1] for f in faces)
    top, bottom = min(f[2] for f in faces), max(f[2] for f in faces)
    # Overlay borders are edges in every frame; moving content averages out. Frame edges count as borders.
    persistence = np.mean([cv2.Canny(cv2.GaussianBlur(g, (3, 3), 0), 40, 120) > 0 for g in grays], axis=0)
    lines = cv2.dilate((persistence >= 0.6).astype(np.uint8), np.ones((3, 3), np.uint8)).astype(np.int32)
    lines[:, [0, -1]] = 1
    lines[[0, -1], :] = 1
    down = np.vstack([np.zeros((1, width), np.int32), np.cumsum(lines, axis=0)])
    across = np.hstack([np.zeros((height, 1), np.int32), np.cumsum(lines, axis=1)])

    def columns(y0, y1):  # share of rows y0..y1 on a line, for every column
        return (down[y1 + 1] - down[y0]) / (y1 - y0 + 1)

    def rows(x0, x1):
        return (across[:, x1 + 1] - across[:, x0]) / (x1 - x0 + 1)

    band = columns(max(0, int(top - size / 2)), min(height - 1, int(bottom + size / 2)))
    side = rows(max(0, int(left - size / 2)), min(width - 1, int(right + size / 2)))

    def candidates(scores, start, stop):
        # One position per line: dilation makes each border a few pixels wide.
        found, run = [], []
        for index in [*range(start, stop), None]:
            if index is not None and scores[index] >= 0.4 and (not run or index == run[-1] + 1):
                run.append(index)
                continue
            if run:
                found.append(max(run, key=lambda i: scores[i]))
            run = [index] if index is not None and scores[index] >= 0.4 else []
        return found[-60:] if start == 0 else found[:60]  # the lines nearest the faces

    lefts = candidates(band, 0, int(left))
    rights = candidates(band, int(right) + 1, width)
    tops = np.array(candidates(side, 0, int(top)), dtype=int)
    bottoms = np.array(candidates(side, int(bottom) + 1, height), dtype=int)
    if not (lefts and rights and len(tops) and len(bottoms)):
        return None
    # Camera pixels change in every frame (sensor noise, people moving); UI, borders and bars do not.
    stack = np.array(grays, dtype=np.int16)
    alive = (np.median(np.abs(np.diff(stack, axis=0)), axis=0) >= 1).astype(np.int32)
    living = np.pad(alive.cumsum(0).cumsum(1), ((1, 0), (1, 0)))
    y0s, y1s = tops[:, None], bottoms[None, :]
    spans = y1s - y0s + 1
    found = []
    for x0 in lefts:
        for x1 in rights:
            w = x1 - x0 + 1
            if not 1.8 * size <= w <= 14 * size:
                continue
            ok = (spans >= 1.6 * size) & (w / spans >= 0.6) & (w / spans <= 2.4)
            ok &= (w * spans >= 0.015 * width * height) & (w * spans <= 0.4 * width * height)
            ok &= (down[y1s + 1, x0] - down[y0s, x0]) / spans >= 0.72
            ok &= (down[y1s + 1, x1] - down[y0s, x1]) / spans >= 0.72
            edges = rows(x0, x1)
            ok &= (edges[tops] >= 0.72)[:, None] & (edges[bottoms] >= 0.72)[None, :]
            for i, j in zip(*np.nonzero(ok), strict=True):
                found.append((int(w * spans[i, j]), x0, int(tops[i]), x1, int(bottoms[j])))

    # Largest bordered box that is camera footage throughout. Static person outlines inside a webcam
    # form smaller boxes too; a box spilling into UI or a still background is not alive enough.
    def share(x0, y0, x1, y1):  # living part of the pixels strictly between the lines
        total = living[y1, x1] - living[y0 + 1, x1] - living[y1, x0 + 1] + living[y0 + 1, x0 + 1]
        return total / max(1, (x1 - x0 - 1) * (y1 - y0 - 1))

    for _, x0, y0, x1, y1 in sorted(found, reverse=True):
        if share(x0, y0, x1, y1) < 0.8:
            continue
        # Each edge too: a box stretched over a still margin or bar has one dead side.
        dx, dy = max(4, (x1 - x0) // 12), max(4, (y1 - y0) // 12)
        strips = ((x0, y0, x0 + dx, y1), (x1 - dx, y0, x1, y1), (x0, y0, x1, y0 + dy), (x0, y1 - dy, x1, y1))
        if min(share(*strip) for strip in strips) < 0.6:
            continue
        # Step inside the border so its line never shows in the crop.
        x0, y0, x1, y1 = x0 + 2, y0 + 2, x1 - 2, y1 - 2
        return {
            "x": round(x0 / width, 4),
            "y": round(y0 / height, 4),
            "w": round((x1 - x0) / width, 4),
            "h": round((y1 - y0) / height, 4),
        }
    return None


HARDWARE_ENCODERS = ("h264_nvenc", "h264_amf")


def available_encoder(preference="auto") -> str:
    """The first GPU encoder that really encodes here (NVIDIA, then AMD), else the CPU."""
    if preference == "cpu":
        return "libx264"
    for encoder in HARDWARE_ENCODERS:
        try:
            run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=s=256x256:d=0.2",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:v",
                    encoder,
                    "-f",
                    "null",
                    "-",
                ],
                timeout=20,
            )
            return encoder
        except (RuntimeError, FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return "libx264"


def render(
    source: Path, destination: Path, payload: dict, encoder="libx264", logo: Path | None = None
) -> dict:
    work = destination.parent
    length = payload["end"] - payload["start"]
    subtitles = work / "captions.ass"
    rules = payload.get("rules") or {}
    from boti.styles import EditStyle, top_title

    editing = EditStyle.model_validate(payload.get("editing") or {})
    overlays = {
        "captions": rules.get("captions", True),
        "watermark_text": rules.get("watermark_text", ""),
        "watermark_position": rules.get("watermark_position", "top_right"),
        "hook": top_title(payload),
        "title_margin": 340 if rules.get("logo_sha256") or rules.get("watermark_text") else 270,
    }
    if rules.get("logo_sha256") and (logo is None or sha256(logo) != rules["logo_sha256"]):
        # Never deliver a campaign clip silently missing its required logo.
        raise ValueError("Logoja e fushatës mungon ose nuk përputhet me rregullat")
    from boti.video import bitrate_scale, output_size

    # Export size from the central video settings (720x1280 by default). Layout constants below are
    # designed on a 1080-wide canvas and scaled by k; captions use a fixed 1080x1920 ASS canvas that
    # libass scales to the frame, so they look the same at every size.
    out_w, out_h = output_size(payload)
    k = out_w / 1080

    def even(value):
        return max(2, int(round(value / 2)) * 2)

    audio_filter, audio_report = loudness_filter(source, length, VOICE_CLEANUP)
    info = probe(source)
    stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    width, height = stream["width"], stream["height"]
    profile = payload.get("profile", {})
    mode = "fit" if payload.get("force_fit") else profile.get("mode", "auto")
    if mode == "auto":
        mode = payload.get("content_type", "mixed")
    camera, camera_source = None, ""
    if mode != "fit" and width / height > 1.2:
        camera, camera_source = profile.get("camera"), "profile"
        if not camera:
            camera, camera_source = find_webcam(source), "auto"
    center = face_center(source) if mode == "talk" and not camera else None
    layout = "fit"
    if camera:
        from boti.models import Box

        box = Box.model_validate(camera)
        crop_w, crop_h = max(2, int(width * box.w) // 2 * 2), max(2, int(height * box.h) // 2 * 2)
        crop_x = min(int(width * box.x) // 2 * 2, (width - crop_w) // 2 * 2)
        crop_y = min(int(height * box.y) // 2 * 2, (height - crop_h) // 2 * 2)
        # Streamer on top at the webcam's own shape, the screen filling the rest: no empty bands.
        cam_design = int(min(840, max(560, 1080 * crop_h / crop_w))) // 2 * 2
        cam_h = even(cam_design * k)
        screen_h = out_h - cam_h
        view_w = min(width, int(height * out_w / screen_h)) // 2 * 2
        view_h = min(height, int(view_w * screen_h / out_w)) // 2 * 2
        view_x = (width - view_w) // 2
        if crop_x < view_x + view_w and view_x < crop_x + crop_w:
            # Keep the webcam out of the screen half instead of showing the streamer twice.
            if crop_x + crop_w / 2 < width / 2:
                view_x = min(width - view_w, crop_x + crop_w)
            else:
                view_x = max(0, crop_x - view_w)
        view_x, view_y = view_x // 2 * 2, (height - view_h) // 4 * 2
        seam = even(6 * k)
        graph = (
            f"[0:v]split=2[g][c];[c]crop={crop_w}:{crop_h}:{crop_x}:{crop_y},"
            f"scale={out_w}:{cam_h}:force_original_aspect_ratio=increase:flags=lanczos,"
            # Faces sit in the upper part of a webcam: trim tall cams mostly from the bottom.
            f"crop={out_w}:{cam_h}:(iw-ow)/2:(ih-oh)*0.3[c1];"
            f"[g]crop={view_w}:{view_h}:{view_x}:{view_y},"
            f"scale={out_w}:{screen_h}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={out_w}:{screen_h}[g1];"
            f"[c1][g1]vstack=inputs=2,drawbox=x=0:y={cam_h - seam // 2}:w=iw:h={seam}:color=black@0.6:t=fill[layout];"
        )
        layout = "camera_game"
        # The headline sits across the seam, not over the streamer's face (ASS canvas units).
        overlays["title_margin"] = cam_design - 40
    elif center is not None and width / height > 9 / 16:
        crop_width = int(height * 9 / 16) // 2 * 2
        left = int(max(0, min(width - crop_width, center * width - crop_width / 2))) // 2 * 2
        graph = f"[0:v]crop={crop_width}:{height}:{left}:0,scale={out_w}:{out_h}:flags=lanczos[layout];"
        layout = "speaker"
    else:
        # The blurred backdrop is built at a quarter of the size and enlarged: the same look as a
        # full-size 24 px blur at a fraction of the cost (the blur used to dominate render time).
        small_w, small_h = even(out_w / 4), even(out_h / 4)
        background = f"boxblur={max(2, round(24 * small_w / 1080))}:2" + (
            ",eq=brightness=-0.045:saturation=0.9" if editing.background_dim else ""
        )
        graph = (
            f"[0:v]split=2[bg][fg];[bg]scale={small_w}:{small_h}:force_original_aspect_ratio=increase,"
            f"crop={small_w}:{small_h},{background},scale={out_w}:{out_h}:flags=bicubic[back];"
            f"[fg]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=lanczos[front];"
            "[back][front]overlay=(W-w)/2:(H-h)/2[layout];"
        )
    captions_ass(
        payload.get("segments", []),
        subtitles,
        length,
        payload.get("caption_style", "highlight"),
        overlays,
        editing.model_dump(),
    )
    cinematic = editing.look == "cinematic"
    if cinematic:
        # Film grade: slightly lower saturation, cool shadows / warm highlights, soft S-curve with
        # lifted blacks. Applied to the source so the blurred background matches the foreground.
        graph = (
            "[0:v]eq=contrast=1.05:saturation=0.9:gamma=0.98,"
            "colorbalance=rs=-0.04:bs=0.05:rh=0.05:bh=-0.04,"
            "curves=master='0/0.03 0.3/0.26 0.7/0.76 1/0.97'[graded];" + graph.replace("[0:v]", "[graded]", 1)
        )
    elif editing.color_enhance:
        graph = "[0:v]eq=contrast=1.025:saturation=1.06:brightness=0.003[graded];" + graph.replace(
            "[0:v]", "[graded]", 1
        )
    # The delivery is always 30 FPS. Drop surplus frames before scaling/blur/effects.
    graph = "[0:v]fps=30[timed];" + graph.replace("[0:v]", "[timed]", 1)
    # Light luma-only sharpening restores the detail lost to scaling; chroma is left alone so
    # edges never ring with colour. Captions/logos are drawn later and stay untouched.
    sharpen = "unsharp=5:5:0.35:5:5:0"
    vignette = "setsar=1,vignette=angle=PI/4.5:aspect=9/16:eval=init:dither=0"
    # No film grain: measured 2.6-7x larger files, and platforms re-encode it away.
    if cinematic or editing.vignette == "soft":
        # One static lens map per render; keep captions/logos crisp above the effect.
        graph += f"[layout]{sharpen},{vignette}[finished];"
    else:
        graph += f"[layout]{sharpen}[finished];"
    # Short fades in/out of black over the finished frame, captions included.
    finish = (
        f"fade=t=in:st=0:d=0.2,fade=t=out:st={max(0, length - 0.3):.3f}:d=0.3,format=yuv420p"
        if cinematic
        else "format=yuv420p"
    )
    if cinematic:
        audio_filter += f",afade=t=in:st=0:d=0.15,afade=t=out:st={max(0, length - 0.3):.3f}:d=0.3"
    if rules.get("logo_sha256"):
        # Bounded size keeps the logo out of the caption area whatever its aspect ratio.
        graph += (
            f"[1:v]scale={even(260 * k)}:{even(150 * k)}:force_original_aspect_ratio=decrease:flags=lanczos,"
            "format=rgba,colorchannelmixer=aa=0.92[logo];"
            "[finished]setsar=1,subtitles=filename=captions.ass[text];"
            f"[text][logo]{logo_overlay(rules.get('logo_position', 'top_left'), k)},{finish}[out]"
        )
    else:
        graph += f"[finished]setsar=1,subtitles=filename=captions.ass,{finish}[out]"
    # Bitrate budgets follow the pixel count: 720x1280 needs ~44% of the 1080x1920 budget.
    scale = bitrate_scale((out_w, out_h))

    def rate(megabits):
        return f"{max(1, round(megabits * scale, 1)):g}M"

    video_options = {
        "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "20", "-b:v", "0"],
        "h264_amf": ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "vbr_peak", "-b:v", rate(9)],
    }.get(encoder, ["-c:v", "libx264", "-preset", "fast", "-crf", "20"])
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        *(["-i", str(logo)] if rules.get("logo_sha256") else []),
        "-filter_complex",
        graph,
        "-map",
        "[out]",
        "-map",
        "0:a:0",
        "-t",
        str(length),
        *video_options,
        "-profile:v",
        "high",
        "-maxrate",
        rate(20),
        "-bufsize",
        rate(40),
        "-g",
        "60",
        "-af",
        audio_filter,
        "-ar",
        "48000",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(destination),
    ]
    try:
        run(command, cwd=work)
    except RuntimeError:
        if encoder in HARDWARE_ENCODERS:
            return render(source, destination, payload, "libx264", logo)
        raise
    return {
        **validate_output(
            destination,
            length,
            rules.get("min_seconds", 20),
            rules.get("max_seconds", 60),
            (out_w, out_h),
        ),
        "layout": layout,
        **({"camera": {**camera, "source": camera_source}} if camera else {}),
        "encoder": encoder,
        "audio": audio_report,
        "editing": editing.render_options(),
        # Evidence for the compliance check: exactly which campaign overlays are burned into these bytes.
        "overlays": {
            "captions": bool(overlays["captions"]),
            "watermark": overlays["watermark_text"],
            "logo": rules.get("logo_sha256", ""),
            "hook": bool(overlays["hook"]),
        },
    }


def dependencies() -> dict:
    tools = {name: bool(shutil.which(name)) for name in ("ffmpeg", "ffprobe")}
    if tools["ffmpeg"]:
        try:
            filters = run(["ffmpeg", "-hide_banner", "-filters"], timeout=20).stdout.decode()
            tools["subtitles"] = "subtitles" in filters
        except RuntimeError:
            tools["subtitles"] = False
    return tools
