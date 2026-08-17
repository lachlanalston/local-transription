"""Measure transcription throughput on this box before you pick a model.

Run it inside the built image so it uses the same CPU libraries as the
service, reusing the cached model volume:

  docker run --rm \
    -v "$PWD/samples:/s" -v local-transcription_whisper-models:/models \
    local-transcription:latest python -u /srv/tools/bench.py /s/sample.wav

Every case prints an "xRT" figure: multiples of realtime. 2.0x means a
one-hour call finishes in thirty minutes.
"""

import os
import subprocess
import sys
import time

from faster_whisper import WhisperModel

sys.path.insert(0, "/srv")
from app.config import default_cpu_threads  # noqa: E402

DEFAULT_CASES = [
    ("large-v3-turbo", 5),
    ("distil-large-v3", 5),
    ("small.en", 5),
]


def duration_of(path: str) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    )
    return float(out.stdout.strip())


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit("usage: bench.py <audio-file> [model[:beam] ...]")

    audio = sys.argv[1]
    seconds = duration_of(audio)

    cases = []
    for spec in sys.argv[2:]:
        name, _, beam = spec.partition(":")
        cases.append((name, int(beam or 5)))
    cases = cases or DEFAULT_CASES

    threads = int(os.environ.get("WHISPER_CPU_THREADS", "0")) \
        or default_cpu_threads()

    print(f"audio: {audio} ({seconds:.0f}s)   threads: {threads}\n")
    print(f"{'model':<20} {'beam':>4} {'secs':>7} {'xRT':>7}  {'1h call':>9}")

    for name, beam in cases:
        model = WhisperModel(
            name, device="cpu", compute_type=os.environ.get(
                "WHISPER_COMPUTE_TYPE", "int8"),
            cpu_threads=threads, num_workers=1, download_root="/models",
        )
        start = time.perf_counter()
        segments, _ = model.transcribe(
            audio, beam_size=beam, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
            condition_on_previous_text=False,
        )
        for _ in segments:
            pass
        elapsed = time.perf_counter() - start
        rate = seconds / elapsed
        print(f"{name:<20} {beam:>4} {elapsed:>7.1f} {rate:>6.2f}x "
              f"{60 / rate:>8.0f}m")
        del model


if __name__ == "__main__":
    main()
