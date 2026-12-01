import os
import uuid
import subprocess
import tempfile
import shutil
import threading
import sqlite3
import json
from pathlib import Path
from urllib.parse import urlparse

import requests
from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Future Scope AI Footage Assembler")

DATA = Path(os.getenv("DATA_DIR", "/data"))
DATA.mkdir(parents=True, exist_ok=True)

OUT = DATA / "assembled"
OUT.mkdir(parents=True, exist_ok=True)

DB = DATA / "jobs.sqlite3"

TOKEN = os.getenv("ASSEMBLER_TOKEN", "")
MAX_BYTES = int(os.getenv("MAX_DOWNLOAD_BYTES", str(300 * 1024 * 1024)))

lock = threading.Lock()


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
    allowed = {"status", "stage", "video_url", "clip_count", "error"}
    fields = {k: v for k, v in fields.items() if k in allowed}

    if not fields:
        return

    sql = ", ".join(f"{k}=?" for k in fields)
    values = list(fields.values())

    with db() as con:
        con.execute(
            f"UPDATE jobs SET {sql} WHERE job_id=?",
            values + [job_id]
        )


def get_job(job_id):
    with db() as con:
        row = con.execute(
            "SELECT * FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()

    return dict(row) if row else None


def authorize(token):
    if TOKEN and token != TOKEN:
        raise HTTPException(status_code=401, detail="Invalid assembler token")


def download_file(url, target):
    parsed = urlparse(url)

    if parsed.scheme != "https" or not parsed.hostname:
        raise HTTPException(
            status_code=400,
            detail="Only HTTPS URLs are allowed"
        )

    total = 0

    try:
        with requests.get(
            url,
            stream=True,
            timeout=(15, 120),
            headers={"User-Agent": "FutureScopeAI-Assembler/1.0"}
        ) as r:
            r.raise_for_status()

            with open(target, "wb") as f:
                for chunk in r.iter_content(1024 * 1024):
                    if not chunk:
                        continue

                    total += len(chunk)

                    if total > MAX_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail="Download exceeds download limit"
                        )

                    f.write(chunk)

    except HTTPException:
        raise
    except Exception as e:
        raise RuntimeError(f"Download failed: {str(e)[:300]}")


def process_job(job_id, urls, audio_url):
    work = Path(tempfile.mkdtemp(prefix=f"job-{job_id}-"))
    output = OUT / f"{job_id}.mp4"

    try:
        update_job(
            job_id,
            status="processing",
            stage="Downloading and normalizing clips",
            error=None
        )

        files = []

        for i, url in enumerate(urls):
            update_job(
                job_id,
                stage=f"Processing clip {i + 1}/{len(urls)}"
            )

            clip = work / f"clip-{i:03d}.mp4"
            download_file(url, clip)

            normalized = work / f"normalized-{i:03d}.mp4"

            cmd = [
                "ffmpeg", "-y", "-fflags", "+genpts",
                "-i", str(clip),
                "-map", "0:v:0",
                "-vf",
                "scale=1920:1080:force_original_aspect_ratio=decrease,"
                "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,"
                "setsar=1,fps=30",
                "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "23", "-pix_fmt", "yuv420p",
                "-an", "-avoid_negative_ts", "make_zero",
                "-movflags", "+faststart",
                str(normalized)
            ]

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=300
            )

            if result.returncode:
                raise RuntimeError(
                    f"Normalization failed on clip {i + 1}: "
                    f"{result.stderr[-2000:]}"
                )

            files.append(normalized)

        update_job(job_id, stage="Joining clips")

        listfile = work / "concat.txt"

        listfile.write_text(
            "".join(
                "file '" + p.as_posix() + "'\n"
                for p in files
            ),
            encoding="utf-8"
        )

        silent_video = work / "silent-video.mp4"

        result = subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", str(listfile),
                "-c", "copy",
                "-movflags", "+faststart",
                str(silent_video)
            ],
            capture_output=True,
            text=True,
            timeout=600
        )

        if result.returncode:
            raise RuntimeError(
                f"Concat failed: {result.stderr[-2000:]}"
            )

        update_job(job_id, stage="Downloading narration")

        audio = work / "narration.mp3"
        download_file(audio_url, audio)

        update_job(job_id, stage="Merging narration and video")

        result = subprocess.run(
            [
                "ffmpeg", "-y",
                "-stream_loop", "-1", "-i", str(silent_video),
                "-i", str(audio),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "23", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k",
                "-shortest", "-movflags", "+faststart",
                str(output)
            ],
            capture_output=True,
            text=True,
            timeout=1200
        )

        if result.returncode:
            raise RuntimeError(
                f"Audio merge failed: {result.stderr[-2000:]}"
            )

        update_job(
            job_id,
            status="completed",
            stage="Completed",
            video_url=f"/video/{job_id}",
            clip_count=len(files),
            error=None
        )

    except Exception as e:
        update_job(
            job_id,
            status="failed",
            stage="Failed",
            error=str(e)[:4000]
        )

    finally:
        shutil.rmtree(work, ignore_errors=True)


def launch_job(job_id, urls, audio_url):
    thread = threading.Thread(
        target=process_job,
        args=(job_id, urls, audio_url),
        daemon=True
    )
    thread.start()


class AssembleRequest(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=40)
    audio_url: str


@app.on_event("startup")
def startup():
    init_db()

    with db() as con:
        interrupted = con.execute(
            "SELECT job_id, urls, audio_url FROM jobs "
            "WHERE status IN ('queued','processing')"
        ).fetchall()

        con.execute(
            "UPDATE jobs SET status='queued', stage='Queued after restart' "
            "WHERE status IN ('queued','processing')"
        )

    for row in interrupted:
        launch_job(
            row["job_id"],
            json.loads(row["urls"]),
            row["audio_url"]
        )


@app.get("/")
def health():
    return {
        "status": "ok",
        "service": "Future Scope AI Footage Assembler"
    }


@app.post("/assemble")
def assemble(
    body: AssembleRequest,
    x_assembler_token: str = Header(default="")
):
    authorize(x_assembler_token)

    job_id = uuid.uuid4().hex

    with db() as con:
        con.execute(
            "INSERT INTO jobs "
            "(job_id,status,stage,video_url,clip_count,error,urls,audio_url) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                job_id, "queued", "Queued", None, 0, None,
                json.dumps(body.urls), body.audio_url
            )
        )

    launch_job(job_id, body.urls, body.audio_url)

    return {
        "job_id": job_id,
        "status": "queued",
        "status_url": f"/status/{job_id}"
    }


@app.get("/status/{job_id}")
def status(job_id: str):
    job = get_job(job_id)

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    job.pop("urls", None)
    job.pop("audio_url", None)

    return job


@app.get("/video/{job_id}")
def get_video(job_id: str):
    path = OUT / f"{job_id}.mp4"

    if not path.exists():
        raise HTTPException(status_code=404, detail="Video not found")

    return FileResponse(
        path,
        media_type="video/mp4",
        filename=f"{job_id}.mp4"
)
