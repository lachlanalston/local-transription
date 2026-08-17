"""FastAPI entrypoint: upload, watch, download, destroy."""

import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles

from . import config as cfg, formats, jobs as jobs_mod, transcribe

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("app")

STATIC_DIR = Path(__file__).parent / "static"
CHUNK = 1024 * 1024
manager = jobs_mod.JobManager()


@asynccontextmanager
async def lifespan(_: FastAPI):
    await manager.start()
    if cfg.PRELOAD_MODEL:
        # Warm the model in the background so the first upload isn't billed
        # for the download and load time.
        asyncio.create_task(asyncio.to_thread(transcribe.get_model))
    try:
        yield
    finally:
        await manager.stop()


app = FastAPI(title="local-transcription", docs_url=None, redoc_url=None,
              lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def safe_name(raw: str) -> str:
    """Keep the basename only, strip control characters, cap the length."""
    name = os.path.basename(raw or "").strip() or "recording"
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    return name[:120]


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
async def health() -> dict:
    return {
        "ok": True,
        "model": cfg.MODEL,
        "device": cfg.DEVICE,
        "compute_type": cfg.COMPUTE_TYPE,
        "cpu_threads": cfg.CPU_THREADS,
        "max_upload_mb": cfg.MAX_UPLOAD_BYTES // (1024 * 1024),
        "retention_minutes": cfg.RESULT_TTL_SECONDS // 60,
    }


@app.post("/api/jobs")
async def create_job(
    file: UploadFile = File(...),
    speaker_split: str = Form("false"),
) -> JSONResponse:
    filename = safe_name(file.filename or "")
    extension = Path(filename).suffix.lower()
    if extension and extension not in cfg.ACCEPTED_EXTENSIONS:
        raise HTTPException(
            415, f"Unsupported file type '{extension}'."
        )

    wants_split = speaker_split.strip().lower() in ("1", "true", "yes", "on")
    try:
        job = manager.create(filename, wants_split)
    except jobs_mod.QueueFull:
        raise HTTPException(503, "Queue is full. Try again in a few minutes.")

    target = job.workdir / "source"
    written = 0
    try:
        with open(target, "wb") as handle:
            while chunk := await file.read(CHUNK):
                written += len(chunk)
                if written > cfg.MAX_UPLOAD_BYTES:
                    manager.discard(job)
                    raise HTTPException(
                        413,
                        f"File exceeds the "
                        f"{cfg.MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit.",
                    )
                handle.write(chunk)
    except HTTPException:
        raise
    except OSError:
        manager.discard(job)
        log.exception("failed writing upload to disk")
        raise HTTPException(500, "Could not store the upload.")

    if written == 0:
        manager.discard(job)
        raise HTTPException(400, "The uploaded file is empty.")

    job.size = written
    await manager.submit(job)
    return JSONResponse({"id": job.id}, status_code=202)


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str) -> dict:
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(404, "This job no longer exists.")
    return manager.snapshot(job)


@app.get("/api/jobs/{job_id}/transcript")
async def transcript(job_id: str, fmt: str = "txt",
                     timestamps: bool = False,
                     download: bool = False) -> Response:
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(404, "This transcript has already been deleted.")
    if job.status != jobs_mod.DONE:
        raise HTTPException(409, "This job has not finished.")
    if fmt not in formats.RENDERERS:
        raise HTTPException(400, f"Unknown format '{fmt}'.")

    if fmt == "txt":
        body = formats.as_text(job.segments, timestamps=timestamps)
        content_type = "text/plain; charset=utf-8"
    else:
        body, content_type = formats.render(fmt, job.segments)

    headers = {"Cache-Control": "no-store"}
    if download:
        stem = Path(job.filename).stem or "transcript"
        ascii_stem = re.sub(r"[^A-Za-z0-9._-]", "_", stem)[:80]
        headers["Content-Disposition"] = (
            f'attachment; filename="{ascii_stem}.{fmt}"'
        )
    return Response(content=body, media_type=content_type, headers=headers)


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str) -> Response:
    manager.cancel(job_id)
    return Response(status_code=204)


@app.get("/robots.txt")
async def robots() -> PlainTextResponse:
    return PlainTextResponse("User-agent: *\nDisallow: /\n")
