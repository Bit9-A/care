import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path

from django.conf import settings

from tv_signage.models import TvPlaylistVideo
from tv_signage.services.queue_flow import _invalidate_facility_snapshot_cache

logger = logging.getLogger(__name__)


def _probe_duration_seconds(file_path: str) -> int:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                file_path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return max(0, int(round(float(res.stdout.strip()))))
    except Exception:
        pass
    return 0


def _convert_video_worker(video_id, source_path: str) -> None:
    try:
        video = TvPlaylistVideo.objects.filter(pk=video_id).first()
        if video is None:
            return

        ffmpeg = shutil.which("ffmpeg")
        media_root = Path(getattr(settings, "MEDIA_ROOT", "/tmp"))
        target_dir = media_root / "tv_videos" / str(video.facility_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        webm_path = target_dir / f"{video.id}.webm"

        if ffmpeg:
            cmd = [
                ffmpeg,
                "-y",
                "-i",
                source_path,
                "-vf",
                "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease",
                "-c:v",
                "libvpx",
                "-b:v",
                "1M",
                "-crf",
                "30",
                "-deadline",
                "realtime",
                "-cpu-used",
                "4",
                "-c:a",
                "libvorbis",
                "-q:a",
                "4",
                str(webm_path),
            ]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
            if proc.returncode != 0 or not webm_path.exists():
                # Fallback a libvpx-vp9 / opus si libvpx no está compilado
                cmd_vp9 = [
                    ffmpeg,
                    "-y",
                    "-i",
                    source_path,
                    "-vf",
                    "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease",
                    "-c:v",
                    "libvpx-vp9",
                    "-crf",
                    "32",
                    "-b:v",
                    "0",
                    "-deadline",
                    "realtime",
                    "-cpu-used",
                    "6",
                    "-c:a",
                    "libopus",
                    str(webm_path),
                ]
                proc = subprocess.run(
                    cmd_vp9,
                    capture_output=True,
                    text=True,
                    timeout=600,
                    check=False,
                )

            if proc.returncode == 0 and webm_path.exists():
                duration = _probe_duration_seconds(str(webm_path))
                rel_name = f"tv_videos/{video.facility_id}/{video.id}.webm"
                video.video_file.name = rel_name
                video.duration_seconds = duration
                video.status = TvPlaylistVideo.STATUS_READY
                video.error_message = ""
                video.save(
                    update_fields=[
                        "video_file",
                        "duration_seconds",
                        "status",
                        "error_message",
                    ]
                )
                try:
                    if os.path.exists(source_path) and os.path.abspath(source_path) != os.path.abspath(str(webm_path)):
                        os.remove(source_path)
                except OSError:
                    pass
                _invalidate_facility_snapshot_cache(video.facility_id)
                return

            logger.warning("ffmpeg conversion failed for %s: %s", video_id, proc.stderr[-400:])

        # Fallback: si no hay ffmpeg o falló, conservar el archivo original subido en MEDIA_ROOT
        duration = _probe_duration_seconds(source_path)
        ext = Path(source_path).suffix.lower() or ".mp4"
        fallback_path = target_dir / f"{video.id}{ext}"
        if os.path.abspath(source_path) != os.path.abspath(str(fallback_path)):
            shutil.move(source_path, str(fallback_path))
        video.video_file.name = f"tv_videos/{video.facility_id}/{video.id}{ext}"
        video.duration_seconds = duration
        video.status = TvPlaylistVideo.STATUS_READY
        video.error_message = ""
        video.save(update_fields=["video_file", "duration_seconds", "status", "error_message"])
        _invalidate_facility_snapshot_cache(video.facility_id)
    except Exception as exc:
        logger.exception("Error converting TV playlist video %s", video_id)
        TvPlaylistVideo.objects.filter(pk=video_id).update(
            status=TvPlaylistVideo.STATUS_FAILED,
            error_message=str(exc)[:250],
        )


def enqueue_webm_conversion(video: TvPlaylistVideo, source_path: str) -> None:
    thread = threading.Thread(
        target=_convert_video_worker,
        args=(video.pk, source_path),
        daemon=True,
    )
    thread.start()
