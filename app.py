
import os, uuid, subprocess, tempfile, shutil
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


class AssembleRequest(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=40)
    audio_url: str


def authorize(token):
    if TOKEN and token != TOKEN:
        raise HTTPException(status_code=401, detail="Invalid assembler token")


def download_file(url, target):
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Only HTTPS URLs are allowed")

    total = 0
    try:
        with requests.get(
            url, stream=True, timeout=(15, 120),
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
                            detail="Download exceeds size limit"
                        )
                    f.write(chunk)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Download failed: {str(e)[:180]}"
        )


@app.get("/")
def health():
    return {
        "status": "ok",
        "service": "Future Scope AI Footage Assembler"
    }


@app.post("/assemble")
def assemble(body: AssembleRequest, x_assembler_token: str = Header(default="")):
    authorize(x_assembler_token)

    job = uuid.uuid4().hex
    work = Path(tempfile.mkdtemp(prefix=f"job-{job}-"))
    output = OUT / f"{job}.mp4"

    try:
        files = []

        # Download and normalize each footage clip
        for i, url in enumerate(body.urls):
            clip = work / f"clip-{i:03d}.mp4"
            download_file(url, clip)

            normalized = work / f"normalized-{i:03d}.mp4"

            cmd = [
                "ffmpeg", "-y", "-i", str(clip),
                "-vf",
                "scale=1920:1080:force_original_aspect_ratio=decrease,"
                "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,fps=25",
                "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "23", "-pix_fmt", "yuv420p",
                "-an", "-movflags", "+faststart", str(normalized)
            ]

            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=600
            )

            if result.returncode:
                raise HTTPException(
                    status_code=400,
                    detail=f"FFmpeg normalization failed: {result.stderr[-400:]}"
                )

            files.append(normalized)

        # Join the footage clips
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
            raise HTTPException(
                status_code=400,
                detail=f"Concat failed: {result.stderr[-400:]}"
            )

        # Download narration audio
        audio = work / "narration.mp3"
        download_file(body.audio_url, audio)

        # Loop the footage until narration ends, then combine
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
            raise HTTPException(
                status_code=400,
                detail=f"Audio/video merge failed: {result.stderr[-500:]}"
            )

        return {
            "job_id": job,
            "video_url": f"/video/{job}",
            "clip_count": len(files),
            "audio_added": True
        }

    finally:
        shutil.rmtree(work, ignore_errors=True)


@app.get("/video/{job_id}")
def get_video(job_id: str):
    path = OUT / f"{job_id}.mp4"

    if not path.exists():
        raise HTTPException(status_code=404, detail="Video not found")

    return FileResponse(
        path, media_type="video/mp4", filename=f"{job_id}.mp4"
    )
