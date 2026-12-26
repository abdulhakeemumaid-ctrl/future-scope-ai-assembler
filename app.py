import os
import uuid
import json
import time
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

ASSETS = DATA / "assets"
ASSETS.mkdir(parents=True, exist_ok=True)

WORK_ROOT = Path("/tmp/future-scope-ai-work")
WORK_ROOT.mkdir(parents=True, exist_ok=True)

DB = DATA / "jobs.sqlite3"

TOKEN = os.getenv("ASSEMBLER_TOKEN", "")

MAX_BYTES = int(
    os.getenv("MAX_DOWNLOAD_BYTES", str(300 * 1024 * 1024))
)

MAX_CLIPS = 40
VIDEO_WIDTH = 1280
VIDEO_HEIGHT = 720
VIDEO_FPS = 30
TRANSITION_DURATION = 0.6
MUSIC_VOLUME = 0.06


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

    sql = ", ".join(
        f"{key}=?" for key in fields
    )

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
# STORAGE CLEANUP
# --------------------------------------------------

def cleanup_old_videos():
    videos = []

    for video in OUT.glob("*.mp4"):
        try:
            if video.is_file():
                videos.append(
                    (video, video.stat().st_mtime)
                )
        except OSError:
            continue

    videos.sort(
        key=lambda item: item[1],
        reverse=True
    )

    for video, _ in videos[2:]:
        try:
            video.unlink()
        except OSError:
            pass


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
        raise RuntimeError(
            "Only valid HTTPS download URLs are allowed"
        )

    delays = [10, 20, 40, 60, 60]
    last_error = "Unknown download error"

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

                if (
                    response.status_code == 429
                    or response.status_code >= 500
                ):
                    last_error = (
                        f"HTTP {response.status_code}: "
                        f"{response.reason}"
                    )

                    if attempt < 4:
                        retry_after = response.headers.get(
                            "Retry-After"
                        )

                        try:
                            wait = (
                                min(int(retry_after), 120)
                                if retry_after
                                else delays[attempt]
                            )
                        except (ValueError, TypeError):
                            wait = delays[attempt]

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
                raise RuntimeError(
                    "Downloaded file is empty"
                )

            return

        except requests.exceptions.RequestException as error:
            last_error = str(error)

            if attempt < 4:
                time.sleep(delays[attempt])
                continue

            break

        except Exception as error:
            raise RuntimeError(
                f"Download failed: {str(error)[:500]}"
            ) from error

    raise RuntimeError(
        "Download failed after 5 attempts: "
        + str(last_error)[:500]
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
# WORD-SYNCHRONIZED SUBTITLES
# --------------------------------------------------

def create_word_highlight_subtitles(audio_path, subtitle_path, job_id):
    from faster_whisper import WhisperModel

    update_job(job_id, stage="Transcribing narration for subtitles")

    model = WhisperModel(
        "base.en",
        device="cpu",
        compute_type="int8",
        cpu_threads=2
    )

    segments, info = model.transcribe(
        str(audio_path),
        language="en",
        beam_size=3,
        word_timestamps=True,
        vad_filter=True
    )

    words = []

    for segment in segments:
        for word in (segment.words or []):
            token = (word.word or "").strip()

            if token and word.start is not None and word.end is not None:
                token = token.replace("{", "").replace("}", "")
                token = token.replace("\\", "")

                words.append({
                    "text": token,
                    "start": max(0.0, float(word.start)),
                    "end": max(float(word.start) + 0.05, float(word.end))
                })

    if not words:
        raise RuntimeError("Whisper detected no spoken words")

    def ass_time(seconds):
        cs = max(0, int(round(seconds * 100)))
        return (
            f"{cs // 360000}:"
            f"{(cs // 6000) % 60:02d}:"
            f"{(cs // 100) % 60:02d}."
            f"{cs % 100:02d}"
        )

    phrases = []
    current = []

    for word in words:
        if current and (
            len(current) >= 7
            or word["start"] - current[-1]["end"] > 0.75
        ):
            phrases.append(current)
            current = []

        current.append(word)

    if current:
        phrases.append(current)

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1280",
        "PlayResY: 720",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,DejaVu Sans,44,&H00FFFFFF,&H0000FFFF,&H00101010,&H80000000,-1,0,0,0,100,100,0,0,1,3,1,2,65,65,55,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"
    ]

    for phrase in phrases:
        for active_index, active_word in enumerate(phrase):
            display = []

            for index, item in enumerate(phrase):
                if index == active_index:
                    display.append(
                        "{\\c&H0000FFFF&}" +
                        item["text"] +
                        "{\\c&H00FFFFFF&}"
                    )
                else:
                    display.append(item["text"])

            lines.append(
                f"Dialogue: 0,{ass_time(active_word['start'])},"
                f"{ass_time(max(active_word['start'] + 0.06, active_word['end']))},"
                f"Default,,0,0,0,,{' '.join(display)}"
            )

    subtitle_path.write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8"
    )


def burn_word_highlight_subtitles(video_path, subtitle_path, work_dir, job_id):

    update_job(
        job_id,
        stage="Burning word-highlight subtitles"
    )

    subtitled_output = work_dir / "video_with_subtitles.mp4"

    escaped_path = (
        str(subtitle_path)
        .replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
    )

    command = [
        "ffmpeg",
        "-y",
        "-i", str(video_path),
        "-vf", f"subtitles='{escaped_path}'",
        "-map", "0:v",
        "-map", "0:a?",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "21",
        "-threads", "2",
        "-pix_fmt", "yuv420p",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(subtitled_output)
    ]

    run_ffmpeg(
        command,
        timeout=1800,
        description="Burning word-highlight subtitles"
    )

    if not subtitled_output.exists() or subtitled_output.stat().st_size == 0:
        raise RuntimeError("Subtitle video was not created")

    shutil.move(str(subtitled_output), str(video_path))     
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
            stage="Downloading footage",
            error=""
        )

        # ------------------------------------------
        # DOWNLOAD VIDEO CLIPS
        # ------------------------------------------

        clip_files = []

        total_clips = min(len(urls), MAX_CLIPS)

        for index, url in enumerate(
            urls[:MAX_CLIPS],
            start=1
        ):
            clip_path = work / f"clip_{index:03d}.mp4"

            download_file(url, clip_path)

            clip_files.append(clip_path)

            update_job(
                job_id,
                stage=f"Downloaded clip {index}/{total_clips}",
                clip_count=index
            )

        if not clip_files:
            raise RuntimeError("No video clips were downloaded")

        # ------------------------------------------
        # DOWNLOAD NARRATION
        # ------------------------------------------

        update_job(
            job_id,
            stage="Downloading narration"
        )

        audio_path = work / "narration.mp3"

        download_file(audio_url, audio_path)

        # ------------------------------------------
        # PREPARE VIDEO CLIPS
        # ------------------------------------------

        update_job(
            job_id,
            stage="Preparing video clips"
        )

        prepared_files = []

        for index, clip_path in enumerate(
            clip_files,
            start=1
        ):
            update_job(
                job_id,
                stage=f"Preparing clip {index}/{len(clip_files)}"
            )

            prepared_path = (
                work / f"prepared_{index:03d}.mp4"
            )

            command = [
                "ffmpeg",
                "-y",
                "-i", str(clip_path),
                "-an",
                "-vf",
                (
                    f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:"
                    "force_original_aspect_ratio=decrease,"
                    f"pad={VIDEO_WIDTH}:{VIDEO_HEIGHT}:"
                    "(ow-iw)/2:(oh-ih)/2,"
                    "setsar=1,"
                    f"fps={VIDEO_FPS},"
                    "format=yuv420p"
                ),
                "-r", str(VIDEO_FPS),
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

            if (
                not prepared_path.exists()
                or prepared_path.stat().st_size == 0
            ):
                raise RuntimeError(
                    f"Prepared clip {index} is empty"
                )

            prepared_files.append(prepared_path)

        # ------------------------------------------
        # READ CLIP DURATIONS
        # ------------------------------------------

        update_job(
            job_id,
            stage="Reading video durations"
        )

        durations = []

        for index, clip_path in enumerate(
            prepared_files,
            start=1
        ):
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
                    f"Could not read duration of clip {index}: "
                    + (probe_result.stderr or "")[-1000:]
                )

            try:
                duration = float(
                    probe_result.stdout.strip()
                )
            except ValueError:
                raise RuntimeError(
                    f"Invalid duration for clip {index}"
                )

            if duration <= TRANSITION_DURATION:
                raise RuntimeError(
                    f"Clip {index} is too short for "
                    "the selected transition"
                )

            durations.append(duration)

        # ------------------------------------------
        
        # ------------------------------------------
        # CREATE CINEMATIC TRANSITIONS IN SMALL BATCHES
        # ------------------------------------------

        update_job(
            job_id,
            stage="Creating clip transitions"
        )

        def create_xfade_group(input_files, input_durations, output_file):
            filter_parts = []

            for index in range(len(input_files)):
                filter_parts.append(
                    f"[{index}:v]"
                    "settb=AVTB,"
                    "setpts=PTS-STARTPTS,"
                    f"fps={VIDEO_FPS},"
                    "setsar=1,"
                    "format=yuv420p"
                    f"[v{index}]"
                )

            timeline_duration = input_durations[0]
            previous_label = "v0"

            for index in range(1, len(input_files)):
                offset = timeline_duration - TRANSITION_DURATION
                output_label = f"x{index}"

                filter_parts.append(
                    f"[{previous_label}][v{index}]"
                    "xfade=transition=fade:"
                    f"duration={TRANSITION_DURATION}:"
                    f"offset={offset:.6f}"
                    f"[{output_label}]"
                )

                previous_label = output_label
                timeline_duration += (
                    input_durations[index] - TRANSITION_DURATION
                )

            command = ["ffmpeg", "-y"]

            for clip_path in input_files:
                command.extend(["-i", str(clip_path)])

            command.extend([
                "-filter_complex_threads", "1",
                "-filter_complex", ";".join(filter_parts),
                "-map", f"[{previous_label}]",
                "-an",
                "-r", str(VIDEO_FPS),
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "23",
                "-threads", "2",
                "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                str(output_file)
            ])

            run_ffmpeg(
                command,
                timeout=1200,
                description="Creating video transitions"
            )

            if not output_file.exists() or output_file.stat().st_size == 0:
                raise RuntimeError(
                    f"Transition output is missing: {output_file.name}"
                )

            return timeline_duration

        # First pass: combine clips in groups of five.
        BATCH_SIZE = 5
        batch_files = []
        batch_durations = []

        for start in range(0, len(prepared_files), BATCH_SIZE):
            end = min(start + BATCH_SIZE, len(prepared_files))

            group_files = prepared_files[start:end]
            group_durations = durations[start:end]

            batch_number = len(batch_files) + 1

            update_job(
                job_id,
                stage=(
                    f"Creating transitions batch "
                    f"{batch_number}/{(len(prepared_files) + BATCH_SIZE - 1) // BATCH_SIZE}"
                )
            )

            batch_output = work / f"transition_batch_{batch_number:02d}.mp4"

            batch_duration = create_xfade_group(
                group_files,
                group_durations,
                batch_output
            )

            batch_files.append(batch_output)
            batch_durations.append(batch_duration)

        # Second pass: combine the smaller batches.
        merged_file = work / "all_transitions.mp4"

        update_job(
            job_id,
            stage="Combining transition batches"
        )

        if len(batch_files) == 1:
            shutil.copy2(batch_files[0], merged_file)
        else:
            create_xfade_group(
                batch_files,
                batch_durations,
                merged_file
            )

        if not merged_file.exists() or merged_file.stat().st_size == 0:
            raise RuntimeError(
                "Final transition video was not created"
            )

        # ------------------------------------------
        # ADD NARRATION AND BACKGROUND MUSIC
        # ------------------------------------------

        update_job(
            job_id,
            stage="Adding narration and background music"
        )

        music_path = ASSETS / "background.mp3"

        if music_path.exists():

            audio_filter = (
            "[1:a]volume=1.0,asplit=2[narration][sidechain];"
            f"[2:a]volume={MUSIC_VOLUME}[musiclow];"
            "[musiclow][sidechain]"
            "sidechaincompress=threshold=0.02:"
            "ratio=8:attack=20:release=600[ducked];"
            "[narration][ducked]"
            "amix=inputs=2:"
            "duration=first:"
            "dropout_transition=2[aout]" 
        )

            audio_command = [
                "ffmpeg",
                "-y",
                "-i", str(merged_file),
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
                "-i", str(merged_file),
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
            description="Adding narration and music"
        )
        # ------------------------------------------
        # GENERATE AND BURN WORD-HIGHLIGHT SUBTITLES
        # ------------------------------------------

        subtitle_path = work / "word_highlight_subtitles.ass"

        create_word_highlight_subtitles(
            audio_path,
            subtitle_path,
            job_id
        )

        burn_word_highlight_subtitles(
            output,
            subtitle_path,
            work,
            job_id
        )
        # ------------------------------------------
        # VERIFY FINAL VIDEO
        # ------------------------------------------

        if (
            not output.exists()
            or output.stat().st_size == 0
        ):
            raise RuntimeError(
                "Final video was not created"
            )

        cleanup_old_videos()

        update_job(
            job_id,
            status="completed",
            stage="Completed",
            video_url=f"/video/{job_id}",
            clip_count=len(clip_files),
            error=""
        )

    except Exception as error:

        try:
            if output.exists():
                output.unlink()
        except OSError:
            pass

        update_job(
            job_id,
            status="failed",
            stage="Failed",
            error=str(error)[:4000]
        )

    finally:
        shutil.rmtree(
            work,
            ignore_errors=True
        )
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

    init_db()

    cleanup_old_videos()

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
@app.get("/download/{job_id}")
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
