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

    delays = [10, 20, 40, 60, 60]
    last_error = None

    for attempt in range(5):
        total = 0

        try:
            with requests.get(
                url,
                stream=True,
                timeout=(20, 120),
                headers={
                    "User-Agent": "Mozilla/5.0 FutureScopeAI/1.0"
                }
            ) as response:

                if response.status_code == 429 or response.status_code >= 500:
                    last_error = (
                        f"HTTP {response.status_code}: "
                        f"{response.reason}"
                    )

                    if attempt < 4:
                        retry_after = response.headers.get("Retry-After")
                        try:
                            wait = min(int(retry_after), 120) if retry_after else delays[attempt]
                        except ValueError:
                            wait = delays[attempt]

                        import time
                        time.sleep(wait)
                        continue

                    break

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

            return

        except requests.exceptions.RequestException as error:
            last_error = str(error)

            if attempt < 4:
                import time
                time.sleep(delays[attempt])
                continue

            break

        except Exception as error:
            raise RuntimeError(
                f"Download failed: {str(error)[:500]}"
            )

    raise RuntimeError(
        f"Download failed after 5 attempts: {str(last_error)[:500]}"
    
        )

    # --------------------------------------------------
# FFMPEG HELPER
# --------------------------------------------------

def run_ffmpeg(command, timeout=900, description="FFmpeg"):

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout
    )

    if result.returncode != 0:

        error_text = (
            result.stderr
            or result.stdout
            or "Unknown FFmpeg error"
        )

        raise RuntimeError(
            f"{description}: {error_text[-4000:]}"
        )

    return result
    # --------------------------------------------------
# VIDEO ASSEMBLY
# --------------------------------------------------

def process_job(job_id, urls, audio_url):

    work = Path(
        tempfile.mkdtemp(
            prefix=f"job-{job_id}-",
            dir=str(WORK_ROOT)
        )
    )

    output = OUT / f"{job_id}.mp4"

    try:
        update_job(
            job_id,
            status="processing",
            stage="Downloading footage"
        )

        clip_files = []

        for index, url in enumerate(urls[:MAX_CLIPS], start=1):
            clip_path = work / f"clip_{index:03d}.mp4"

            download_file(url, clip_path)
            clip_files.append(clip_path)

            update_job(
                job_id,
                stage=f"Downloaded clip {index}/{min(len(urls), MAX_CLIPS)}",
                clip_count=index
            )

        update_job(job_id, stage="Downloading narration")

        audio_path = work / "narration.mp3"
        download_file(audio_url, audio_path)

        prepared_files = []

for index, clip_path in enumerate(clip_files, start=1):
    update_job(
        job_id,
        stage=f"Preparing clip {index}/{len(clip_files)}"
    )

            update_job(job_id, stage="Preparing video clips")

        prepared_files = []

        for index, clip_path in enumerate(clip_files, start=1):
            update_job(
                job_id,
                stage=f"Preparing clip {index}/{len(clip_files)}"
            )

            prepared_path = work / f"prepared_{index:03d}.mp4"
        for index, clip_path in enumerate(clip_files, start=1):
            prepared_path = work / f"prepared_{index:03d}.mp4"

            command = [
                "ffmpeg",
                "-y",
                "-i", str(clip_path),
                "-an",
                "-vf",
                (
                    "scale=1920:1080:force_original_aspect_ratio=decrease,"
                    "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,"
                    "setsar=1,"
                    "fps=30"
                ),
                "-r", "30",
                "-vsync", "cfr",
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "23",
                "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                str(prepared_path)
            ]

            run_ffmpeg(
                command,
                timeout=180,
                description=f"Preparing clip {index}"
            )

            prepared_files.append(prepared_path)

        update_job(job_id, stage="Creating clip transitions")

        transition_duration = 0.6
        merged_file = work / "all_transitions.mp4"

        # Read the duration of each prepared clip
        durations = []

        for clip_path in prepared_files:
            probe_command = [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(clip_path)
            ]

            probe_result = subprocess.run(
                probe_command,
                capture_output=True,
                text=True,
                timeout=30
            )

            if probe_result.returncode != 0:
                raise RuntimeError(
                    "Could not read prepared clip duration: "
                    + (probe_result.stderr or "")[-1000:]
                )

            durations.append(
                float(probe_result.stdout.strip())
            )

        # Build one filter graph for all clips
        filter_parts = []

        for index in range(len(prepared_files)):
            filter_parts.append(
                f"[{index}:v]"
                "settb=AVTB,"
                "setpts=PTS-STARTPTS,"
                "fps=30,"
                "format=yuv420p"
                f"[v{index}]"
            )

        timeline_duration = durations[0]
        previous_label = "v0"

        for index in range(1, len(prepared_files)):
            offset = max(
                0.1,
                timeline_duration - transition_duration
            )

            output_label = f"x{index}"

            filter_parts.append(
                f"[{previous_label}][v{index}]"
                f"xfade=transition=fade:"
                f"duration={transition_duration}:"
                f"offset={offset}"
                f"[{output_label}]"
            )

            previous_label = output_label
            timeline_duration += (
                durations[index] - transition_duration
            )

        filter_graph = ";".join(filter_parts)

        command = ["ffmpeg", "-y"]

        for clip_path in prepared_files:
            command.extend(["-i", str(clip_path)])

        command.extend([
            "-filter_complex", filter_graph,
            "-map", f"[{previous_label}]",
            "-an",
            "-r", "30",
            "-vsync", "cfr",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(merged_file)
        ])

        run_ffmpeg(
            command,
            timeout=900,
            description="Creating all clip transitions"
        )

        current_file = merged_file

        update_job(job_id, stage="Adding narration and background music")

        music_path = DATA / "assets" / "background.mp3"

        if music_path.exists():
            audio_filter = (
                "[1:a]volume=1.0[narration];"
                "[2:a]volume=0.12[music];"
                "[narration][music]"
                "amix=inputs=2:duration=first:dropout_transition=2[aout]"
            )

            audio_command = [
                "ffmpeg",
                "-y",
                "-i", str(current_file),
                "-i", str(audio_path),
                "-stream_loop", "-1",
                "-i", str(music_path),
                "-filter_complex", audio_filter,
                "-map", "0:v",
                "-map", "[aout]",
                "-c:v", "copy",
                "-c:a", "aac",
                "-b:a", "192k",
                "-shortest",
                "-movflags", "+faststart",
                str(output)
            ]

        else:
            audio_command = [
                "ffmpeg",
                "-y",
                "-i", str(current_file),
                "-i", str(audio_path),
                "-map", "0:v",
                "-map", "1:a",
                "-c:v", "copy",
                "-c:a", "aac",
                "-b:a", "192k",
                "-shortest",
                "-movflags", "+faststart",
                str(output)
            ]

        run_ffmpeg(
            audio_command,
            timeout=600,
            description="Adding audio"
        )

        if not output.exists() or output.stat().st_size == 0:
            raise RuntimeError("Final video was not created")

        cleanup_old_videos()

        update_job(
            job_id,
            status="completed",
            stage="Completed",
            video_url=f"/download/{job_id}",
            clip_count=len(clip_files),
            error=""
        )

    except Exception as error:
        update_job(
            job_id,
            status="failed",
            stage="Failed",
            error=str(error)[:4000]
        )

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
