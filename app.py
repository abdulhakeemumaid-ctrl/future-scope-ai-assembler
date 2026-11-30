import os, uuid, subprocess, tempfile, shutil, threading
from pathlib import Path
from urllib.parse import urlparse
import requests
from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Future Scope AI Footage Assembler")

OUT = Path(os.getenv("OUTPUT_DIR", "/tmp/assembled"))
OUT.mkdir(parents=True, exist_ok=True)

TOKEN = os.getenv("ASSEMBLER_TOKEN", "")
MAX_BYTES = int(os.getenv("MAX_DOWNLOAD_BYTES", str(300 * 1024 * 1024)))

jobs = {}
lock = threading.Lock()


class AssembleRequest(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=40)
    audio_url: str


def authorize(token):
    if TOKEN and token != TOKEN:
        raise HTTPException(status_code=401, detail="Invalid assembler token")


def download_clip(url, target):
    parsed = urlparse(url)

    if parsed.scheme != "https" or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Only HTTPS clip URLs are allowed")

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
                            detail="Clip exceeds download limit"
                        )

                    f.write(chunk)

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Clip download failed: {str(e)[:180]}"
        )


def process_job(job_id, urls, audio_url):
    work = Path(tempfile.mkdtemp(prefix=f"job-{job_id}-"))
    output = OUT / f"{job_id}.mp4"

    try:
        with lock:
            jobs[job_id]["status"] = "processing"
            jobs[job_id]["stage"] = "Downloading and normalizing clips"

        files = []

        for i, url in enumerate(urls):
            with lock:
                jobs[job_id]["stage"] = f"Processing clip {i + 1}/{len(urls)}"

            clip = work / f"clip-{i:03d}.mp4"
            download_clip(url, clip)

            normalized = work / f"normalized-{i:03d}.mp4"

            cmd = [
                "ffmpeg", "-y", "-i", str(clip),
                "-vf",
                "scale=1920:1080:force_original_aspect_ratio=decrease,"
                "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,fps=25",
                "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "23", "-pix_fmt", "yuv420p",
                "-an", "-movflags", "+faststart",
                str(normalized)
            ]

            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=600
            )

            if result.returncode:
                raise RuntimeError(
                    f"Normalization failed: {result.stderr[-400:]}"
                )

            files.append(normalized)

        with lock:
            jobs[job_id]["stage"] = "Joining clips"

        listfile = work / "concat.txt"

        listfile.write_text(
            "".join("file '" + p.as_posix() + "'\n" for p in files),
            encoding="utf-8"
        )

        silent_video = work / "silent-video.mp4"

        result = subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", str(listfile), "-c", "copy",
                "-movflags", "+faststart", str(silent_video)
            ],
            capture_output=True, text=True, timeout=600
        )

        if result.returncode:
            raise RuntimeError(f"Concat failed: {result.stderr[-400:]}")

        with lock:
            jobs[job_id]["stage"] = "Downloading narration"

        audio = work / "narration.mp3"
        download_clip(audio_url, audio)

        with lock:
            jobs[job_id]["stage"] = "Merging narration and video"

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
            capture_output=True, text=True, timeout=1200
        )

        if result.returncode:
            raise RuntimeError(f"Audio merge failed: {result.stderr[-500:]}")

        with lock:
            jobs[job_id]["status"] = "completed"
            jobs[job_id]["stage"] = "Completed"
            jobs[job_id]["video_url"] = f"/video/{job_id}"
            jobs[job_id]["clip_count"] = len(files)

    except Exception as e:
        with lock:
            jobs[job_id]["status"] = "failed"
            jobs[job_id]["stage"] = "Failed"
            jobs[job_id]["error"] = str(e)

    finally:
        shutil.rmtree(work, ignore_errors=True)


@app.get("/")
def health():
    return {"status": "ok", "service": "Future Scope AI Footage Assembler"}


@app.post("/assemble")
def assemble(
    body: AssembleRequest,
    x_assembler_token: str = Header(default="")
):
    authorize(x_assembler_token)

    job_id = uuid.uuid4().hex

    with lock:
        jobs[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "stage": "Queued",
            "video_url": None,
            "clip_count": 0
        }

    thread = threading.Thread(
        target=process_job,
        args=(job_id, body.urls, body.audio_url),
        daemon=True
    )
    thread.start()

    return {
        "job_id": job_id,
        "status": "queued",
        "status_url": f"/status/{job_id}"
    }


@app.get("/status/{job_id}")
def status(job_id: str):
    with lock:
        job = jobs.get(job_id)

        if not job:
            raise HTTPException(status_code=404, detail="Job not found")

        return dict(job)


@app.get("/video/{job_id}")
def get_video(job_id: str):
    path = OUT / f"{job_id}.mp4"

    if not path.exists():
        raise HTTPException(status_code=404, detail="Video not found")

    return FileResponse(
        path, media_type="video/mp4", filename=f"{job_id}.mp4"
            )
