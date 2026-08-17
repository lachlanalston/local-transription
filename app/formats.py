"""Render transcript segments as plain text, SRT, VTT, or JSON."""

import json
from typing import Optional


def _clock(seconds: float, comma: bool) -> str:
    if seconds < 0:
        seconds = 0.0
    millis = int(round(seconds * 1000))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    sep = "," if comma else "."
    return f"{hours:02d}:{minutes:02d}:{secs:02d}{sep}{millis:03d}"


def _prefix(speaker: Optional[str]) -> str:
    return f"[{speaker}] " if speaker else ""


def as_text(segments: list[dict], timestamps: bool = False) -> str:
    """Readable transcript. Consecutive lines from one speaker are grouped."""
    if not segments:
        return ""

    lines: list[str] = []
    current_speaker = object()  # sentinel: never equal to a real speaker
    buffer: list[str] = []

    def flush() -> None:
        if buffer:
            lines.append(" ".join(buffer))
            buffer.clear()

    for seg in segments:
        if timestamps:
            flush()
            stamp = _clock(seg["start"], comma=False)[:-4]
            lines.append(f"[{stamp}] {_prefix(seg['speaker'])}{seg['text']}")
            continue
        if seg["speaker"] != current_speaker:
            flush()
            current_speaker = seg["speaker"]
            if current_speaker:
                lines.append("")
                lines.append(f"{current_speaker}:")
        buffer.append(seg["text"])

    flush()
    return "\n".join(line for line in lines).strip() + "\n"


def as_srt(segments: list[dict]) -> str:
    blocks = []
    for index, seg in enumerate(segments, start=1):
        blocks.append(
            f"{index}\n"
            f"{_clock(seg['start'], True)} --> {_clock(seg['end'], True)}\n"
            f"{_prefix(seg['speaker'])}{seg['text']}\n"
        )
    return "\n".join(blocks)


def as_vtt(segments: list[dict]) -> str:
    blocks = ["WEBVTT\n"]
    for seg in segments:
        blocks.append(
            f"{_clock(seg['start'], False)} --> {_clock(seg['end'], False)}\n"
            f"{_prefix(seg['speaker'])}{seg['text']}\n"
        )
    return "\n".join(blocks)


def as_json(segments: list[dict]) -> str:
    return json.dumps({"segments": segments}, indent=2, ensure_ascii=False)


RENDERERS = {
    "txt": (as_text, "text/plain; charset=utf-8"),
    "srt": (as_srt, "application/x-subrip; charset=utf-8"),
    "vtt": (as_vtt, "text/vtt; charset=utf-8"),
    "json": (as_json, "application/json; charset=utf-8"),
}


def render(fmt: str, segments: list[dict]) -> tuple[str, str]:
    """Return (body, content_type) for a supported format key."""
    renderer, content_type = RENDERERS[fmt]
    return renderer(segments), content_type
