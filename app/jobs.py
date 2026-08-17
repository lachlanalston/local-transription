"""In-memory job store and serialised transcription workers.

Nothing here touches a database. Audio lives on tmpfs and is shredded the
moment decoding finishes; the transcript lives in RAM until its TTL expires.
"""

import asyncio
import logging
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import audio, config as cfg, transcribe

log = logging.getLogger("jobs")

QUEUED = "queued"
PROCESSING = "processing"
DONE = "done"
ERROR = "error"
CANCELLED = "cancelled"


class QueueFull(Exception):
    """Too many jobs already waiting."""


@dataclass
class Job:
    id: str
    filename: str
    size: int
    speaker_split: bool
    workdir: Path
    created: float = field(default_factory=time.time)
    status: str = QUEUED
    stage: str = "Waiting in queue"
    progress: float = 0.0
    duration: float = 0.0
    channels: int = 0
    language: Optional[str] = None
    segments: list[dict] = field(default_factory=list)
    error: Optional[str] = None
    started: Optional[float] = None
    finished: Optional[float] = None
    expires_at: Optional[float] = None
    cancel_requested: bool = False


def _shred(path: Path) -> None:
    """Remove a job's working directory and everything in it."""
    shutil.rmtree(path, ignore_errors=True)


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._waiting: list[str] = []
        self._tasks: list[asyncio.Task] = []

    # --- lifecycle -----------------------------------------------------

    async def start(self) -> None:
        cfg.WORK_DIR.mkdir(parents=True, exist_ok=True)
        # Clear anything a previous crash left behind.
        for stale in cfg.WORK_DIR.iterdir():
            if stale.is_dir():
                _shred(stale)

        for index in range(max(1, cfg.MAX_CONCURRENT_JOBS)):
            self._tasks.append(asyncio.create_task(self._worker(index)))
        self._tasks.append(asyncio.create_task(self._purge_loop()))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        for job in list(self._jobs.values()):
            _shred(job.workdir)
        self._jobs.clear()

    # --- public API ----------------------------------------------------

    def create(self, filename: str, speaker_split: bool) -> Job:
        if len(self._waiting) >= cfg.QUEUE_MAX:
            raise QueueFull()
        job_id = uuid.uuid4().hex
        workdir = cfg.WORK_DIR / job_id
        workdir.mkdir(parents=True, exist_ok=True)
        job = Job(
            id=job_id,
            filename=filename,
            size=0,
            speaker_split=speaker_split,
            workdir=workdir,
        )
        self._jobs[job_id] = job
        return job

    async def submit(self, job: Job) -> None:
        self._waiting.append(job.id)
        await self._queue.put(job.id)

    def get(self, job_id: str) -> Optional[Job]:
        return self._jobs.get(job_id)

    def discard(self, job: Job) -> None:
        """Drop a job before it was ever queued (e.g. a rejected upload)."""
        self._jobs.pop(job.id, None)
        _shred(job.workdir)

    def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        job.cancel_requested = True
        if job.status == QUEUED:
            if job_id in self._waiting:
                self._waiting.remove(job_id)
            job.status = CANCELLED
            job.stage = "Deleted"
            job.finished = time.time()
            job.expires_at = time.time()
        elif job.status == PROCESSING:
            # Unlink straight away instead of waiting for the decoder to reach
            # a segment boundary. It holds an open descriptor so it keeps
            # reading safely, but the audio is off the filesystem now.
            for path in job.workdir.glob("*"):
                try:
                    path.unlink()
                except OSError:
                    pass
        if job.status in (DONE, ERROR, CANCELLED):
            self._jobs.pop(job_id, None)
            _shred(job.workdir)
        return True

    def queue_position(self, job: Job) -> Optional[int]:
        if job.status != QUEUED:
            return None
        try:
            return self._waiting.index(job.id) + 1
        except ValueError:
            return None

    def snapshot(self, job: Job) -> dict:
        return {
            "id": job.id,
            "filename": job.filename,
            "status": job.status,
            "stage": job.stage,
            "progress": round(job.progress, 4),
            "queue_position": self.queue_position(job),
            "queue_length": len(self._waiting),
            "duration": round(job.duration, 2),
            "channels": job.channels,
            "language": job.language,
            "speaker_split": job.speaker_split,
            "error": job.error,
            "segment_count": len(job.segments),
            "elapsed": round(
                (job.finished or time.time()) - (job.started or job.created), 1
            ),
            "expires_in": (
                max(0, int(job.expires_at - time.time()))
                if job.expires_at else None
            ),
        }

    # --- workers -------------------------------------------------------

    async def _worker(self, index: int) -> None:
        while True:
            job_id = await self._queue.get()
            job = self._jobs.get(job_id)
            if job is None or job.cancel_requested:
                if job_id in self._waiting:
                    self._waiting.remove(job_id)
                continue
            if job_id in self._waiting:
                self._waiting.remove(job_id)
            try:
                await self._process(job)
                if job.status == CANCELLED:
                    self._jobs.pop(job.id, None)
            except asyncio.CancelledError:
                _shred(job.workdir)
                raise
            except Exception:
                log.exception("worker %s crashed on a job", index)
                job.status = ERROR
                job.error = "Internal error while transcribing."
                job.finished = time.time()
                job.expires_at = time.time() + cfg.RESULT_TTL_SECONDS
                _shred(job.workdir)

    async def _process(self, job: Job) -> None:
        job.status = PROCESSING
        job.started = time.time()
        job.stage = "Inspecting audio"
        source = job.workdir / "source"

        try:
            info = await audio.probe(source)
            job.duration = info.duration
            job.channels = info.channels

            use_split = job.speaker_split and info.channels == 2
            if job.speaker_split and not use_split:
                job.speaker_split = False

            if use_split:
                await self._run_split(job, source)
            else:
                await self._run_single(job, source)

            if job.cancel_requested:
                raise transcribe.Cancelled()

            job.progress = 1.0
            job.status = DONE
            job.stage = "Complete"

        except transcribe.Cancelled:
            job.status = CANCELLED
            job.stage = "Deleted"
        except audio.AudioError as exc:
            job.status = ERROR
            job.stage = "Failed"
            job.error = f"Could not read this file as audio: {exc}"
        finally:
            # The recording is destroyed here whether we succeeded or not.
            _shred(job.workdir)
            job.finished = time.time()
            # A cancelled job keeps nothing worth reading, so it expires now
            # rather than sitting in the store for the full TTL.
            job.expires_at = job.finished + (
                0 if job.status == CANCELLED else cfg.RESULT_TTL_SECONDS
            )

    async def _run_single(self, job: Job, source: Path) -> None:
        job.stage = "Preparing audio"
        wav = job.workdir / "audio.wav"
        await audio.to_mono_wav(source, wav)
        source.unlink(missing_ok=True)

        job.stage = "Transcribing"
        segments, language = await asyncio.to_thread(
            transcribe.transcribe_file,
            wav,
            job.duration,
            None,
            lambda fraction: setattr(job, "progress", fraction),
            lambda: job.cancel_requested,
        )
        wav.unlink(missing_ok=True)
        job.segments = segments
        job.language = language

    async def _run_split(self, job: Job, source: Path) -> None:
        job.stage = "Splitting stereo channels"
        left = job.workdir / "left.wav"
        right = job.workdir / "right.wav"
        await audio.split_channels(source, left, right)
        source.unlink(missing_ok=True)

        merged: list[dict] = []
        language = None
        channels = (("Speaker A", left, 0.0), ("Speaker B", right, 0.5))

        for label, path, offset in channels:
            job.stage = f"Transcribing {label.lower()}"
            segments, detected = await asyncio.to_thread(
                transcribe.transcribe_file,
                path,
                job.duration,
                label,
                lambda fraction, base=offset: setattr(
                    job, "progress", base + fraction * 0.5
                ),
                lambda: job.cancel_requested,
            )
            path.unlink(missing_ok=True)
            merged.extend(segments)
            language = language or detected

        merged.sort(key=lambda seg: seg["start"])
        job.segments = merged
        job.language = language

    # --- housekeeping --------------------------------------------------

    async def _purge_loop(self) -> None:
        while True:
            await asyncio.sleep(cfg.PURGE_INTERVAL_SECONDS)
            now = time.time()
            for job_id, job in list(self._jobs.items()):
                if job.expires_at is not None and job.expires_at <= now:
                    self._jobs.pop(job_id, None)
                    _shred(job.workdir)
