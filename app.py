
import os
import uuid
import json
import sqlite3
import threading
import subprocess
import shutil
import tempfile

from pathlib import Path
from urllib.parse import urlparse

import requests
from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

app = FastAPI(title="Future Scope AI Footage Assembler")

DATA = Path(os.getenv("DATA_DIR", "/data"))
DATA.mkdir(parents=True, exist_ok=True)

OUT = DATA / "assembled"
OUT.mkdir(parents=True, exist_ok=True)

WORK_ROOT = Path("/tmp/future-scope-ai-work")
WORK_ROOT.mkdir(parents=True, exist_ok=True)

DB = DATA / "jobs.sqlite3"

TOKEN = os.getenv("ASSEMBLER_TOKEN", "")
MAX_BYTES = int(
    os.getenv("MAX_DOWNLOAD_BYTES", str(300 * 1024 * 1024))
)

MAX_CLIPS = 40


# --------------------------------------------------
# STORAGE CLEANUP
# --------------------------------------------------

def cleanup_old_videos():
    videos = []

    for video in OUT.glob("*.mp4"):
        try:
            if video.is_file():
                videos.append((video, video.stat().st_mtime))
        except OSError:
            continue

    videos.sort(key=lambda item: item[1], reverse=True)

    for video, modified in videos[2:]:
        try:
            video.unlink()
        except OSError:
            continue


# --------------------------------------------------
# DATABASE
# --------------------------------------------------

def db():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                status TEXT,
                stage TEXT,
                video_url TEXT,
                clip_count INTEGER DEFAULT 0,
                error TEXT,
                urls TEXT,
                audio_url TEXT
            )
        """)


def update_job(job_id, **fields):
    allowed = {
        "status",
        "stage",
        "video_url",
        "clip_count",
        "error"
    }

    fields = {
        key: value
        for key, value in fields.items()
        if key in allowed
    }

    if not fields:
        return

    sql = ", ".join(f"{key}=?" for key in fields)

    with db() as con:
        con.execute(
            f"UPDATE jobs SET {sql} WHERE job_id=?",
            list(fields.values()) + [job_id]
        )


def get_job(job_id):
    with db() as con:
        row = con.execute(
            "SELECT * FROM jobs WHERE job_id=?",
            (job_id,)
        ).fetchone()

    return dict(row) if row else None


# --------------------------------------------------
# SECURITY
# --------------------------------------------------

def authorize(token):
    if TOKEN and token != TOKEN:
        raise HTTPException(
            status_code=401,
            detail="Invalid assembler token"
        )


# --------------------------------------------------
# DOWNLOAD FILES
# --------------------------------------------------

def download_file(url, target):
    parsed = urlparse(url)

    if parsed.scheme != "https" or not parsed.hostname:
        raise RuntimeError("Only valid HTTPS download URLs are allowed")

    total = 0

    try:
        with requests.get(
            url,
            stream=True,
            timeout=(20, 120),
            headers={
                "User-Agent": "FutureScopeAI-Assembler/1.0"
            }
        ) as response:

            response.raise_for_status()

            with open(target, "wb") as file:
                for chunk in response.iter_content(
                    chunk_size=1024 * 1024
                ):
                    if not chunk:
                        continue

                    total += len(chunk)

                    if total > MAX_BYTES:
                        raise RuntimeError(
                            "Download exceeds configured size limit"
                        )

                    file.write(chunk)

        if total == 0:
            raise RuntimeError("Downloaded file is empty")

    except Exception as error:
        raise RuntimeError(
            f"Download failed: {str(error)[:500]}"
        )


# --------------------------------------------------
# FFMPEG HELPER
# --------------------------------------------------

def run_ffmpeg(command, timeout, description):
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout
        )

    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"{description}: FFmpeg timed out after {timeout} seconds"
        )

    except Exception as error:
        raise RuntimeError(
            f"{description}: {str(error)[:1000]}"
        )

    if result.returncode != 0:
        error_text = (result.stderr or "")[-3000:]

        raise RuntimeError(
            f"{description}: {error_text}"
        )

    return result


# --------------------------------------------------
# VIDEO ASSEMBLY
# --------------------------------------------------
       def process_job(job_id, urls, audio_url):
    work = Path(tempfile.mkdtemp(prefix=f"job-{job_id}-", dir=str(WORK_ROOT)))
    output = OUT / f"{job_id}.mp4"

    try:
        update_job(job_id, status="processing", stage="Downloading stock footage", error=None)
        files = []
        durations = []

        for i, url in enumerate(urls):
            update_job(job_id, stage=f"Processing clip {i + 1}/{len(urls)}")
            clip = work / f"clip-{i:03d}.mp4"
            download_file(url, clip)

            normalized = work / f"normalized-{i:03d}.mp4"
            command = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-threads", "2", "-filter_threads", "1", "-fflags", "+genpts",
                "-i", str(clip), "-map", "0:v:0", "-an", "-vf",
                "scale=1280:720:force_original_aspect_ratio=decrease,"
                "pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p",
                "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast",
                "-crf", "28", "-pix_fmt", "yuv420p", "-avoid_negative_ts", "make_zero",
                "-movflags", "+faststart", str(normalized)
            ]
            run_ffmpeg(command, timeout=300, description=f"Normalization failed on clip {i + 1}")

            if not normalized.exists() or normalized.stat().st_size == 0:
                raise RuntimeError(f"Clip {i + 1} produced an empty normalized video")

            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(normalized)],
                capture_output=True, text=True, timeout=30
            )
            if probe.returncode != 0:
                raise RuntimeError(f"Could not read duration of clip {i + 1}: {probe.stderr[-1000:]}")
            duration = float(probe.stdout.strip())
            if duration <= 0.8:
                raise RuntimeError(f"Clip {i + 1} is too short for a safe transition ({duration:.2f}s)")

            files.append(normalized)
            durations.append(duration)

        if not files:
            raise RuntimeError("No video clips were downloaded")

        update_job(job_id, stage="Creating cinematic transitions")
        silent_video = work / "silent-video.mp4"
        transition = 0.6 if len(files) > 1 else 0.0

        if len(files) == 1:
            shutil.copy2(files[0], silent_video)
        else:
            inputs = []
            filters = []
            for i, path in enumerate(files):
                inputs.extend(["-i", str(path)])
                filters.append(f"[{i}:v]settb=AVTB,setpts=PTS-STARTPTS,format=yuv420p[v{i}]")

            previous = "v0"
            elapsed = durations[0]
            for i in range(1, len(files)):
                offset = max(0.0, elapsed - transition)
                output_label = f"xf{i}"
                filters.append(
                    f"[{previous}][v{i}]xfade=transition=fade:duration={transition:.3f}:"
                    f"offset={offset:.3f}[{output_label}]"
                )
                previous = output_label
                elapsed += durations[i] - transition

            command = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-filter_complex_threads", "1", *inputs,
                "-filter_complex", ";".join(filters),
                "-map", f"[{previous}]", "-an", "-c:v", "libx264",
                "-threads", "2", "-preset", "ultrafast", "-crf", "28",
                "-pix_fmt", "yuv420p", "-r", "30", "-movflags", "+faststart",
                str(silent_video)
            ]
            run_ffmpeg(command, timeout=1800, description="Creating clip transitions failed")

        if not silent_video.exists() or silent_video.stat().st_size == 0:
            raise RuntimeError("Transition video is empty")

        update_job(job_id, stage="Downloading narration")
        audio = work / "narration.mp3"
        download_file(audio_url, audio)

        update_job(job_id, stage="Mixing narration and background music")
        music = Path("/data/assets/background.mp3")
        if not music.exists():
            raise RuntimeError("Background music file is missing: /data/assets/background.mp3")

        command = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-threads", "2", "-i", str(silent_video), "-i", str(audio),
            "-stream_loop", "-1", "-i", str(music),
            "-filter_complex",
            "[1:a]volume=1.0[narr];[2:a]volume=0.12[music];"
            "[narr][music]amix=inputs=2:duration=first:dropout_transition=2[aout]",
            "-map", "0:v:0", "-map", "[aout]", "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart",
            str(output)
        ]
        run_ffmpeg(command, timeout=1200, description="Audio and video merging failed")

        if not output.exists() or output.stat().st_size == 0:
            raise RuntimeError("Final video file is empty")

        update_job(job_id, status="completed", stage="Completed",
                   video_url=f"/video/{job_id}", clip_count=len(files), error=None)

    except Exception as error:
        update_job(job_id, status="failed", stage="Failed", error=str(error)[:4000])
    finally:
        shutil.rmtree(work, ignore_errors=True) 
# --------------------------------------------------
# BACKGROUND JOB
# --------------------------------------------------

def launch_job(job_id, urls, audio_url):

    thread = threading.Thread(
        target=process_job,
        args=(job_id, urls, audio_url),
        daemon=True
    )

    thread.start()


# --------------------------------------------------
# REQUEST MODEL
# --------------------------------------------------

class AssembleRequest(BaseModel):

    urls: list[str] = Field(
        min_length=1,
        max_length=MAX_CLIPS
    )

    audio_url: str


# --------------------------------------------------
# STARTUP
# --------------------------------------------------

@app.on_event("startup")
def startup():

    cleanup_old_videos()

    init_db()

    with db() as con:

        interrupted = con.execute(
            """
            SELECT job_id, urls, audio_url
            FROM jobs
            WHERE status IN ('queued', 'processing')
            """
        ).fetchall()

        con.execute(
            """
            UPDATE jobs
            SET status='queued',
                stage='Queued after restart'
            WHERE status IN ('queued', 'processing')
            """
        )

    for row in interrupted:

        launch_job(
            row["job_id"],
            json.loads(row["urls"]),
            row["audio_url"]
        )


# --------------------------------------------------
# HEALTH CHECK
# --------------------------------------------------

@app.get("/")
def health():

    return {
        "status": "ok",
        "service": "Future Scope AI Footage Assembler"
    }


# --------------------------------------------------
# START ASSEMBLY
# --------------------------------------------------

@app.post("/assemble")
def assemble(
    body: AssembleRequest,
    x_assembler_token: str = Header(default="")
):

    authorize(x_assembler_token)

    job_id = uuid.uuid4().hex

    with db() as con:

        con.execute(
            """
            INSERT INTO jobs
            (
                job_id,
                status,
                stage,
                video_url,
                clip_count,
                error,
                urls,
                audio_url
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                "queued",
                "Queued",
                None,
                0,
                None,
                json.dumps(body.urls),
                body.audio_url
            )
        )

    launch_job(
        job_id,
        body.urls,
        body.audio_url
    )

    return {
        "job_id": job_id,
        "status": "queued",
        "status_url": f"/status/{job_id}"
    }


# --------------------------------------------------
# CHECK JOB STATUS
# --------------------------------------------------

@app.get("/status/{job_id}")
def status(job_id: str):

    job = get_job(job_id)

    if not job:
        raise HTTPException(
            status_code=404,
            detail="Job not found"
        )

    job.pop("urls", None)
    job.pop("audio_url", None)

    return job


# --------------------------------------------------
# GET COMPLETED VIDEO
# --------------------------------------------------

@app.get("/video/{job_id}")
def get_video(job_id: str):

    job = get_job(job_id)

    if not job or job["status"] != "completed":
        raise HTTPException(
            status_code=404,
            detail="Completed video not available"
        )

    path = OUT / f"{job_id}.mp4"

    if not path.exists():
        raise HTTPException(
            status_code=404,
            detail="Video file not found"
        )

    return FileResponse(
        path,
        media_type="video/mp4",
        filename=f"{job_id}.mp4"
    )
