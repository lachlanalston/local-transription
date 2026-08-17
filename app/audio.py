"""ffmpeg/ffprobe wrappers: probe, normalise, and split stereo call recordings."""

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path


class AudioError(Exception):
    """Raised when ffmpeg/ffprobe cannot handle the uploaded file."""


@dataclass
class AudioInfo:
    duration: float
    channels: int
    codec: str


async def _run(*args: str) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        tail = stderr.decode("utf-8", "replace").strip().splitlines()
        detail = tail[-1] if tail else f"exit code {proc.returncode}"
        raise AudioError(detail)
    return stdout


async def probe(path: Path) -> AudioInfo:
    """Read duration/channel count without decoding the whole file."""
    raw = await _run(
        "ffprobe", "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=channels,codec_name",
        "-show_entries", "format=duration",
        "-of", "json",
        str(path),
    )
    try:
        data = json.loads(raw or b"{}")
        stream = (data.get("streams") or [{}])[0]
        duration = float(data.get("format", {}).get("duration") or 0.0)
    except (ValueError, IndexError, TypeError) as exc:
        raise AudioError("could not read audio stream") from exc

    if not stream:
        raise AudioError("file contains no audio stream")

    return AudioInfo(
        duration=duration,
        channels=int(stream.get("channels") or 0),
        codec=str(stream.get("codec_name") or "unknown"),
    )


async def to_mono_wav(src: Path, dst: Path) -> None:
    """Downmix to the 16 kHz mono PCM that Whisper expects."""
    await _run(
        "ffmpeg", "-nostdin", "-y", "-v", "error",
        "-i", str(src),
        "-vn", "-map", "0:a:0",
        "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        str(dst),
    )


async def split_channels(src: Path, left: Path, right: Path) -> None:
    """Write each stereo channel to its own 16 kHz mono file.

    On a two-track call recording (agent on one channel, caller on the other)
    this gives perfect speaker separation with no diarisation model.
    """
    # `pan` rather than `channelsplit` because plenty of call recorders emit
    # two channels with no declared layout, which channelsplit refuses.
    await _run(
        "ffmpeg", "-nostdin", "-y", "-v", "error",
        "-i", str(src),
        "-filter_complex",
        "[0:a:0]pan=mono|c0=c0[l];[0:a:0]pan=mono|c0=c1[r]",
        "-map", "[l]", "-ar", "16000", "-c:a", "pcm_s16le", str(left),
        "-map", "[r]", "-ar", "16000", "-c:a", "pcm_s16le", str(right),
    )
