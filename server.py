"""AdCombiner — Open-source local batch video ad combiner (Hooks x Bodies x CTAs)."""

from __future__ import annotations

import itertools
import json
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
DATA_DIR = BASE_DIR / "workspace"
CLIPS_DIR = DATA_DIR / "clips"
OUTPUT_DIR = DATA_DIR / "outputs"
TEMP_DIR = DATA_DIR / "temp"

SLOTS = ("hooks", "bodies", "ctas")
ALLOWED_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}
FIT_MODES = {"blur", "cover", "contain"}

ASPECT_PRESETS = {
    "9:16": (1080, 1920),
    "4:5": (1080, 1350),
    "1:1": (1080, 1080),
    "16:9": (1920, 1080),
}

JOBS: dict[str, dict] = {}
CANCEL_EVENTS: dict[str, threading.Event] = {}
JOBS_LOCK = threading.Lock()


def ensure_dirs() -> None:
    """Create workspace directories for clips, temporary renders, and outputs."""
    for slot in SLOTS:
        (CLIPS_DIR / slot).mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    TEMP_DIR.mkdir(parents=True, exist_ok=True)


def sanitize_filename(name: str) -> str:
    """Return a safe single-segment filename preserving extension."""
    base = Path(name).name
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(base).stem).strip("._-") or "clip"
    ext = Path(base).suffix.lower()
    if ext not in ALLOWED_EXTS:
        ext = ".mp4"
    return f"{stem}{ext}"


def sanitize_prefix(prefix: str) -> str:
    """Return a filesystem-safe ad naming prefix."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", prefix).strip("_-")
    return cleaned or "Ad"


def unique_output_path(directory: Path, desired_name: str) -> Path:
    """Avoid filename collisions when multiple combos share sanitized stems."""
    candidate = directory / desired_name
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    ext = candidate.suffix
    counter = 2
    while (directory / f"{stem}_{counter}{ext}").exists():
        counter += 1
    return directory / f"{stem}_{counter}{ext}"


def probe_clip(path: Path) -> dict:
    """Inspect clip duration, dimensions, and audio presence using ffprobe."""
    info = {"duration": 0.0, "width": 0, "height": 0, "has_audio": False}
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode != 0:
            return info
        payload = json.loads(res.stdout or "{}")
        dur = payload.get("format", {}).get("duration")
        if dur is not None:
            info["duration"] = round(float(dur), 2)
        for stream in payload.get("streams", []):
            ctype = stream.get("codec_type")
            if ctype == "video" and not info["width"]:
                info["width"] = int(stream.get("width") or 0)
                info["height"] = int(stream.get("height") or 0)
            elif ctype == "audio":
                info["has_audio"] = True
    except (OSError, ValueError, json.JSONDecodeError, subprocess.TimeoutExpired):
        pass
    return info


def list_slot_clips(slot: str) -> list[dict]:
    """List uploaded clips in a given slot sorted by modification time."""
    slot_dir = CLIPS_DIR / slot
    items = []
    if not slot_dir.exists():
        return items
    for file_path in sorted(slot_dir.iterdir(), key=lambda p: p.stat().st_mtime):
        if file_path.is_file() and file_path.suffix.lower() in ALLOWED_EXTS:
            meta = probe_clip(file_path)
            items.append(
                {
                    "name": file_path.name,
                    "slot": slot,
                    "size_bytes": file_path.stat().st_size,
                    "url": f"/media/clips/{slot}/{file_path.name}",
                    **meta,
                }
            )
    return items


def build_video_filter(width: int, height: int, fps: int, fit_mode: str) -> tuple[str, bool]:
    """Build FFmpeg video filtergraph for blur, cover, or contain framing.

    Returns (filter_string, uses_filter_complex).
    """
    if fit_mode == "cover":
        vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},"
            f"fps={fps},format=yuv420p,setsar=1"
        )
        return vf, False
    if fit_mode == "blur":
        fc = (
            f"[0:v]split=2[bg_in][fg_in];"
            f"[bg_in]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},boxblur=24:2[bg];"
            f"[fg_in]scale={width}:{height}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,fps={fps},format=yuv420p,setsar=1[vout]"
        )
        return fc, True
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
        f"fps={fps},format=yuv420p,setsar=1"
    )
    return vf, False


def normalize_clip(
    input_path: Path,
    output_path: Path,
    width: int,
    height: int,
    fps: int,
    fit_mode: str,
    normalize_audio: bool,
) -> None:
    """Normalize resolution, CFR framerate, pixel format, and audio for seamless concat."""
    meta = probe_clip(input_path)
    if meta["duration"] <= 0:
        raise RuntimeError(f"Invalid or unreadable video clip: {input_path.name}")

    v_filter, uses_complex = build_video_filter(width, height, fps, fit_mode)

    cmd = ["ffmpeg", "-y", "-i", str(input_path)]
    if not meta["has_audio"]:
        cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])

    audio_chain = "aresample=async=1:first_pts=0"
    if meta["has_audio"] and normalize_audio:
        audio_chain = f"loudnorm=I=-14:TP=-1.5:LRA=11,{audio_chain}"

    if uses_complex:
        audio_src = "0:a:0" if meta["has_audio"] else "1:a:0"
        full_complex = f"{v_filter};[{audio_src}]{audio_chain}[aout]"
        cmd.extend(["-filter_complex", full_complex, "-map", "[vout]", "-map", "[aout]"])
    else:
        cmd.extend(["-vf", v_filter, "-af", audio_chain])
        cmd.extend(["-map", "0:v:0", "-map", "0:a:0" if meta["has_audio"] else "1:a:0"])

    cmd.extend(
        [
            "-fps_mode",
            "cfr",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "21",
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-b:a",
            "192k",
        ]
    )
    if not meta["has_audio"]:
        cmd.append("-shortest")
    cmd.append(str(output_path))

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg normalize failed for {input_path.name}: {res.stderr[-400:]}")


def concat_clips(clips: list[Path], output_path: Path) -> None:
    """Stitch normalized clips together using FFmpeg concat filter."""
    inputs: list[str] = []
    filter_parts: list[str] = []
    for idx, clip in enumerate(clips):
        inputs.extend(["-i", str(clip)])
        filter_parts.append(f"[{idx}:v][{idx}:a]")
    filter_complex = "".join(filter_parts) + f"concat=n={len(clips)}:v=1:a=1[v][a]"

    cmd = [
        "ffmpeg",
        "-y",
        *inputs,
        "-filter_complex",
        filter_complex,
        "-map",
        "[v]",
        "-map",
        "[a]",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "20",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg concat failed: {res.stderr[-400:]}")


def generate_demo_clips() -> list[dict]:
    """Generate lightweight sample Hook, Body, and CTA clips locally via FFmpeg."""
    ensure_dirs()
    specs = [
        ("hooks", "Hook_Problem.mp4", "#e11d48", 440, 2.0),
        ("hooks", "Hook_Question.mp4", "#7c3aed", 523, 2.0),
        ("bodies", "Body_ProductDemo.mp4", "#0284c7", 330, 3.0),
        ("ctas", "CTA_ShopNow.mp4", "#059669", 659, 1.5),
    ]
    created = []
    for slot, fname, color, freq, dur in specs:
        dest = CLIPS_DIR / slot / fname
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=720x1280:r=30:d={dur}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:sample_rate=44100:duration={dur}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(dest),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise RuntimeError(f"Failed generating demo clip {fname}: {res.stderr[-300:]}")
        created.append({"slot": slot, "name": fname})
    return created


def update_job(job_id: str, **fields) -> None:
    """Thread-safe update of a render job's state."""
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(fields)


def is_cancelled(job_id: str) -> bool:
    ev = CANCEL_EVENTS.get(job_id)
    return bool(ev and ev.is_set())


def run_render_job(job_id: str, config: dict) -> None:
    """Execute clip normalization and permutation stitching in a background thread."""
    job_temp = TEMP_DIR / job_id
    job_out = OUTPUT_DIR / job_id
    job_temp.mkdir(parents=True, exist_ok=True)
    job_out.mkdir(parents=True, exist_ok=True)

    try:
        aspect = config.get("aspect", "9:16")
        width, height = ASPECT_PRESETS.get(aspect, (1080, 1920))
        fps = int(config.get("fps", 30))
        fit_mode = config.get("fit_mode", "blur")
        if fit_mode not in FIT_MODES:
            fit_mode = "blur"
        normalize_audio = bool(config.get("normalize_audio", True))
        prefix = sanitize_prefix(config.get("prefix", "Ad"))

        selected_hooks = config["hooks"] if "hooks" in config else [c["name"] for c in list_slot_clips("hooks")]
        selected_bodies = config["bodies"] if "bodies" in config else [c["name"] for c in list_slot_clips("bodies")]
        selected_ctas = config["ctas"] if "ctas" in config else [c["name"] for c in list_slot_clips("ctas")]

        hook_paths = [CLIPS_DIR / "hooks" / Path(n).name for n in selected_hooks if (CLIPS_DIR / "hooks" / Path(n).name).is_file()]
        body_paths = [CLIPS_DIR / "bodies" / Path(n).name for n in selected_bodies if (CLIPS_DIR / "bodies" / Path(n).name).is_file()]
        cta_paths = [CLIPS_DIR / "ctas" / Path(n).name for n in selected_ctas if (CLIPS_DIR / "ctas" / Path(n).name).is_file()]

        if not hook_paths or not body_paths:
            raise ValueError("At least 1 Hook and 1 Body clip are required.")

        cta_choices: list[Path | None] = cta_paths if cta_paths else [None]
        combos = list(itertools.product(hook_paths, body_paths, cta_choices))

        unique_sources: dict[tuple[str, str], Path] = {}
        for slot, paths in (("hooks", hook_paths), ("bodies", body_paths), ("ctas", cta_paths)):
            for p in paths:
                unique_sources[(slot, p.name)] = p

        total_steps = len(unique_sources) + len(combos)
        completed = 0
        update_job(job_id, status="running", total=len(combos), completed=0, progress=0, current_label="Normalizing source clips...")

        normalized_map: dict[tuple[str, str], Path] = {}
        for idx, ((slot, name), src_path) in enumerate(unique_sources.items()):
            if is_cancelled(job_id):
                update_job(job_id, status="cancelled", current_label="Cancelled by user.")
                return
            update_job(job_id, current_label=f"Normalizing {slot[:-1]}: {name}")
            norm_path = job_temp / f"{idx}_{slot}_{sanitize_filename(name)}"
            normalize_clip(src_path, norm_path, width, height, fps, fit_mode, normalize_audio)
            normalized_map[(slot, name)] = norm_path
            completed += 1
            update_job(job_id, progress=int((completed / total_steps) * 100))

        outputs = []
        for idx, (h_path, b_path, c_path) in enumerate(combos, start=1):
            if is_cancelled(job_id):
                update_job(job_id, status="cancelled", current_label=f"Cancelled after {len(outputs)} variants.")
                return
            parts = [prefix, Path(h_path).stem, Path(b_path).stem]
            clips_to_join = [normalized_map[("hooks", h_path.name)], normalized_map[("bodies", b_path.name)]]
            if c_path is not None:
                parts.append(Path(c_path).stem)
                clips_to_join.append(normalized_map[("ctas", c_path.name)])

            desired = sanitize_filename("_".join(parts) + ".mp4")
            out_path = unique_output_path(job_out, desired)
            update_job(job_id, current_label=f"Rendering variant {idx}/{len(combos)}: {out_path.name}")
            concat_clips(clips_to_join, out_path)

            meta = probe_clip(out_path)
            outputs.append(
                {
                    "filename": out_path.name,
                    "size_bytes": out_path.stat().st_size,
                    "duration": meta["duration"],
                    "url": f"/media/outputs/{job_id}/{out_path.name}",
                }
            )
            completed += 1
            update_job(
                job_id,
                completed=idx,
                progress=int((completed / total_steps) * 100),
                outputs=outputs,
            )

        zip_name = f"{prefix}_variants_{job_id[:8]}.zip"
        zip_path = job_out / zip_name
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in outputs:
                zf.write(job_out / item["filename"], arcname=item["filename"])

        update_job(
            job_id,
            status="done",
            progress=100,
            current_label=f"Done! {len(outputs)} variants rendered.",
            outputs=outputs,
            zip_url=f"/media/outputs/{job_id}/{zip_name}",
        )
    except Exception as exc:
        update_job(job_id, status="error", error=str(exc), current_label=f"Error: {exc}")
    finally:
        shutil.rmtree(job_temp, ignore_errors=True)
        CANCEL_EVENTS.pop(job_id, None)


class AdCombinerHandler(BaseHTTPRequestHandler):
    """HTTP request handler serving static UI, media assets, and render APIs."""

    server_version = "AdCombiner/1.1"

    def log_message(self, format: str, *args) -> None:
        return

    def send_json(self, payload: dict | list, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def serve_file(self, file_path: Path, as_attachment: bool = False) -> None:
        if not file_path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        mime, _ = mimetypes.guess_type(str(file_path))
        mime = mime or "application/octet-stream"
        size = file_path.stat().st_size

        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            start_str, _, end_str = range_header[6:].partition("-")
            start = int(start_str) if start_str else 0
            end = int(end_str) if end_str else size - 1
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                return
            remaining = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(remaining))
            self.end_headers()
            with file_path.open("rb") as fh:
                fh.seek(start)
                while remaining > 0:
                    chunk = fh.read(min(remaining, 1024 * 256))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "bytes")
        if as_attachment:
            self.send_header("Content-Disposition", f'attachment; filename="{file_path.name}"')
        self.end_headers()
        with file_path.open("rb") as fh:
            shutil.copyfileobj(fh, self.wfile, length=1024 * 256)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        if path == "/" or path == "/index.html":
            self.serve_file(PUBLIC_DIR / "index.html")
            return

        if path == "/api/health":
            self.send_json(
                {
                    "ok": True,
                    "ffmpeg": bool(shutil.which("ffmpeg")),
                    "ffprobe": bool(shutil.which("ffprobe")),
                }
            )
            return

        if path == "/api/clips":
            self.send_json({slot: list_slot_clips(slot) for slot in SLOTS})
            return

        if path.startswith("/api/jobs/"):
            job_id = path.removeprefix("/api/jobs/").strip("/")
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            if not job:
                self.send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                return
            self.send_json(job)
            return

        if path.startswith("/media/clips/"):
            parts = path.removeprefix("/media/clips/").split("/", 1)
            if len(parts) == 2 and parts[0] in SLOTS:
                target = CLIPS_DIR / parts[0] / Path(parts[1]).name
                self.serve_file(target)
                return

        if path.startswith("/media/outputs/"):
            parts = path.removeprefix("/media/outputs/").split("/", 1)
            if len(parts) == 2:
                job_id = re.sub(r"[^A-Za-z0-9_-]", "", parts[0])
                target = OUTPUT_DIR / job_id / Path(parts[1]).name
                qs = parse_qs(parsed.query)
                self.serve_file(target, as_attachment=qs.get("download") == ["1"])
                return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        if path == "/api/demo-clips":
            try:
                created = generate_demo_clips()
                self.send_json({"created": created}, HTTPStatus.CREATED)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/upload":
            qs = parse_qs(parsed.query)
            slot = (qs.get("slot") or [""])[0]
            if slot not in SLOTS:
                self.send_json({"error": "Invalid slot"}, HTTPStatus.BAD_REQUEST)
                return

            raw_name = self.headers.get("X-Filename", f"clip_{int(time.time())}.mp4")
            filename = sanitize_filename(unquote(raw_name))
            dest = unique_output_path(CLIPS_DIR / slot, filename)

            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0:
                self.send_json({"error": "Empty body"}, HTTPStatus.BAD_REQUEST)
                return

            remaining = content_length
            with dest.open("wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 1024 * 256))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)

            meta = probe_clip(dest)
            if meta["duration"] <= 0:
                dest.unlink(missing_ok=True)
                self.send_json({"error": f"'{filename}' is not a valid readable video file."}, HTTPStatus.BAD_REQUEST)
                return

            self.send_json(
                {
                    "name": dest.name,
                    "slot": slot,
                    "size_bytes": dest.stat().st_size,
                    "url": f"/media/clips/{slot}/{dest.name}",
                    **meta,
                },
                HTTPStatus.CREATED,
            )
            return

        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            job_id = path.removeprefix("/api/jobs/").removesuffix("/cancel").strip("/")
            ev = CANCEL_EVENTS.get(job_id)
            if ev:
                ev.set()
                self.send_json({"cancelling": True})
            else:
                self.send_json({"cancelling": False})
            return

        if path == "/api/render":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                config = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                self.send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return

            job_id = uuid.uuid4().hex[:12]
            CANCEL_EVENTS[job_id] = threading.Event()
            with JOBS_LOCK:
                JOBS[job_id] = {
                    "job_id": job_id,
                    "status": "queued",
                    "progress": 0,
                    "completed": 0,
                    "total": 0,
                    "current_label": "Queued...",
                    "outputs": [],
                    "zip_url": None,
                    "error": None,
                }
            thread = threading.Thread(target=run_render_job, args=(job_id, config), daemon=True)
            thread.start()
            self.send_json({"job_id": job_id}, HTTPStatus.ACCEPTED)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        if path.startswith("/api/clips/"):
            parts = path.removeprefix("/api/clips/").split("/", 1)
            if len(parts) == 2 and parts[0] in SLOTS:
                target = CLIPS_DIR / parts[0] / Path(parts[1]).name
                if target.is_file():
                    target.unlink()
                    self.send_json({"deleted": target.name})
                    return
            self.send_json({"error": "Clip not found"}, HTTPStatus.NOT_FOUND)
            return

        if path == "/api/clips":
            for slot in SLOTS:
                for p in (CLIPS_DIR / slot).iterdir():
                    if p.is_file():
                        p.unlink()
            self.send_json({"cleared": True})
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")


def main() -> None:
    """Start the local AdCombiner server."""
    ensure_dirs()
    port = int(os.environ.get("ADCOMBINER_PORT", "8765"))
    server = ThreadingHTTPServer(("127.0.0.1", port), AdCombinerHandler)
    print(f"AdCombiner running at http://127.0.0.1:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down AdCombiner.")
        server.server_close()


if __name__ == "__main__":
    main()
