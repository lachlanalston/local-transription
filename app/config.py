"""Runtime configuration, all overridable by environment variable."""

import os
from pathlib import Path


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _physical_cores() -> int:
    """Count physical cores, ignoring SMT siblings.

    Measured on a 12-core/24-thread Zen 5: 12 threads runs 1.3x faster than
    24, because the hyperthread siblings just contend for the same vector
    units. CTranslate2's own default is slower still, so we set this
    explicitly rather than passing 0.
    """
    try:
        pairs: set[tuple[str, str]] = set()
        package = core = None
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("physical id"):
                package = line.split(":", 1)[1].strip()
            elif line.startswith("core id"):
                core = line.split(":", 1)[1].strip()
            elif not line.strip():
                if package is not None and core is not None:
                    pairs.add((package, core))
                package = core = None
        if package is not None and core is not None:
            pairs.add((package, core))
        if pairs:
            return len(pairs)
    except OSError:
        pass
    return max(1, (os.cpu_count() or 2) // 2)


def _cgroup_cpu_limit() -> int | None:
    """Honour a `--cpus` / `cpus:` limit if the container has one."""
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            return max(1, int(float(quota) / float(period)))
    except (OSError, ValueError):
        pass
    try:
        quota = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read_text())
        period = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read_text())
        if quota > 0 and period > 0:
            return max(1, quota // period)
    except (OSError, ValueError):
        pass
    return None


def default_cpu_threads() -> int:
    threads = _physical_cores()
    limit = _cgroup_cpu_limit()
    if limit is not None:
        threads = min(threads, limit)
    try:
        threads = min(threads, len(os.sched_getaffinity(0)))
    except AttributeError:
        pass
    return max(1, threads)


# --- model -------------------------------------------------------------
# Measured on a 12-core Zen 5 at int8 (see docs/HANDOVER.md):
# large-v3-turbo  : 1.85x realtime, multilingual, near large-v3 accuracy
# distil-large-v3 : 2.43x realtime, English only
# small.en        : 2.29x realtime — slower AND worse than distil, so it is
#                   only worth it on a memory-constrained box
MODEL = os.getenv("WHISPER_MODEL", "large-v3-turbo")
DEVICE = os.getenv("WHISPER_DEVICE", "cpu")
COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "int8")
# 0 means "one thread per physical core", which measures fastest.
CPU_THREADS = _int("WHISPER_CPU_THREADS", 0) or default_cpu_threads()
NUM_WORKERS = _int("WHISPER_NUM_WORKERS", 1)
BEAM_SIZE = _int("WHISPER_BEAM_SIZE", 5)
# Empty means autodetect. Pin to "en" for a speed win on English-only calls.
LANGUAGE = os.getenv("WHISPER_LANGUAGE", "").strip() or None
VAD_ENABLED = _bool("WHISPER_VAD", True)
VAD_MIN_SILENCE_MS = _int("WHISPER_VAD_MIN_SILENCE_MS", 500)
MODEL_CACHE_DIR = os.getenv("MODEL_CACHE_DIR", "/models")
PRELOAD_MODEL = _bool("PRELOAD_MODEL", True)

# --- service -----------------------------------------------------------
# CPU-only: running two transcriptions at once is worse than half speed each,
# so the default is a strict single-file pipeline with a visible queue.
MAX_CONCURRENT_JOBS = _int("MAX_CONCURRENT_JOBS", 1)
QUEUE_MAX = _int("QUEUE_MAX", 50)
MAX_UPLOAD_BYTES = _int("MAX_UPLOAD_MB", 500) * 1024 * 1024
RESULT_TTL_SECONDS = _int("RESULT_TTL_MINUTES", 30) * 60
PURGE_INTERVAL_SECONDS = _int("PURGE_INTERVAL_SECONDS", 30)
WORK_DIR = Path(os.getenv("WORK_DIR", "/tmp/transcribe"))

ACCEPTED_EXTENSIONS = {
    ".wav", ".mp3", ".m4a", ".mp4", ".aac", ".flac", ".ogg", ".oga",
    ".opus", ".wma", ".amr", ".aiff", ".aif", ".webm", ".mkv", ".mov",
    ".gsm", ".3gp", ".caf",
}
