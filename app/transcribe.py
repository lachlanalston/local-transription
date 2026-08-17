"""faster-whisper wrapper. Blocking — always call from a worker thread."""

import logging
import threading
from pathlib import Path
from typing import Callable, Optional

from faster_whisper import WhisperModel

from . import config as cfg

log = logging.getLogger("transcribe")

_model: Optional[WhisperModel] = None
_model_lock = threading.Lock()


class Cancelled(Exception):
    """The job was purged by the user while it was decoding."""


def get_model() -> WhisperModel:
    """Load the model once and share it across jobs."""
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                log.info(
                    "loading model=%s device=%s compute_type=%s threads=%s",
                    cfg.MODEL, cfg.DEVICE, cfg.COMPUTE_TYPE, cfg.CPU_THREADS,
                )
                _model = WhisperModel(
                    cfg.MODEL,
                    device=cfg.DEVICE,
                    compute_type=cfg.COMPUTE_TYPE,
                    cpu_threads=cfg.CPU_THREADS,
                    num_workers=cfg.NUM_WORKERS,
                    download_root=cfg.MODEL_CACHE_DIR,
                )
                log.info("model ready")
    return _model


def transcribe_file(
    path: Path,
    duration: float,
    speaker: Optional[str] = None,
    on_progress: Optional[Callable[[float], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> tuple[list[dict], Optional[str]]:
    """Decode one audio file into a list of segment dicts.

    Returns (segments, detected_language). Progress is reported as a 0..1
    fraction derived from the timestamp of the last emitted segment.
    """
    model = get_model()

    vad_parameters = (
        {"min_silence_duration_ms": cfg.VAD_MIN_SILENCE_MS}
        if cfg.VAD_ENABLED
        else None
    )

    segment_iter, info = model.transcribe(
        str(path),
        language=cfg.LANGUAGE,
        beam_size=cfg.BEAM_SIZE,
        vad_filter=cfg.VAD_ENABLED,
        vad_parameters=vad_parameters,
        # Call recordings are full of silence and hold music; carrying decoder
        # context across those gaps is the main cause of hallucinated loops.
        condition_on_previous_text=False,
    )

    segments: list[dict] = []
    for seg in segment_iter:
        if should_cancel is not None and should_cancel():
            raise Cancelled()
        text = seg.text.strip()
        if text:
            segments.append({
                "start": float(seg.start),
                "end": float(seg.end),
                "text": text,
                "speaker": speaker,
            })
        if on_progress is not None and duration > 0:
            on_progress(min(1.0, float(seg.end) / duration))

    return segments, getattr(info, "language", None)
