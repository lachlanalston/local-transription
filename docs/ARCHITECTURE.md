# Architecture

How the thing actually works, and why it is shaped this way. Read this before
changing anything in `app/`.

## The one-line version

A single container runs FastAPI, holds every job in a Python dict, decodes
audio one file at a time in a worker thread, and deletes the audio the instant
it is done. There is no database because there is nothing worth persisting.

## Why not an off-the-shelf app

Scriberr, Whishper and friends are all built around a library: accounts, a
database, a media archive you browse later. The requirement here was the
opposite — a shredder, not a shelf. Ripping the persistence out of one of
those is more work than the ~700 lines this took, and every upgrade would
fight you. That trade flips the moment someone asks for history or search.

## Request lifecycle

```
browser                     FastAPI                  worker thread
   |                           |                          |
   |-- POST /api/jobs -------->|                          |
   |    multipart              | create Job, mkdir on     |
   |                           | tmpfs, stream chunks     |
   |                           | to workdir/source        |
   |<-- 202 {"id"} ------------| enqueue                  |
   |                           |                          |
   |-- GET /api/jobs/{id} ---->| snapshot()               |
   |<-- status, progress ------|   (polled every 800 ms)  |
   |                           |                          |
   |                           |--- ffprobe: duration,    |
   |                           |    channel count         |
   |                           |--- ffmpeg: 16 kHz mono   |
   |                           |    wav (or channel split)|
   |                           |--- to_thread ----------->| faster-whisper
   |                           |                          | yields segments
   |                           |<-- progress per segment -|
   |                           |--- shred workdir         |
   |                           |                          |
   |-- GET .../transcript ---->| render from RAM          |
   |<-- text ------------------|                          |
   |                           |                          |
   |            (30 min later) | purge loop drops the job |
```

## Modules

| File | Responsibility |
|---|---|
| `app/config.py` | Env parsing, CPU topology detection. No logic beyond defaults. |
| `app/audio.py` | Every `ffmpeg`/`ffprobe` call. Raises `AudioError` for anything unreadable. |
| `app/transcribe.py` | faster-whisper. **Blocking** — only ever call from a thread. |
| `app/jobs.py` | Job dataclass, in-memory store, queue, workers, purge loop. The heart of it. |
| `app/formats.py` | Pure rendering: segments in, txt/srt/vtt/json out. No I/O. |
| `app/main.py` | HTTP surface only. Thin — logic belongs in `jobs.py`. |
| `app/static/` | One page, vanilla JS, no build step, no external requests. |
| `tools/bench.py` | Throughput benchmark. Not imported by the service. |

## Decisions worth not re-litigating

**Everything in RAM, nothing in a database.** The product promise is that
nothing survives. A database would be a second place to forget to delete from.
Consequence: a container restart loses in-flight jobs and every transcript.
That is the intended behaviour, not a gap.

**Audio on tmpfs, never a disk-backed volume.** `docker-compose.yml` mounts
`/tmp/transcribe` as tmpfs with `mode=0700,uid=10001,gid=10001`, matching the
unprivileged `scribe` user in the Dockerfile. Without the uid/gid the mount
lands root-owned and the app cannot write to it — this is exactly how the
first boot failed.

**The workdir is shredded in a `finally`.** Success, failure, cancellation,
crash — `_process()` always removes it. If you add an early return anywhere in
that function, keep it inside the `try`.

**Cancelling a decoding job unlinks the audio immediately** rather than
waiting for the worker to notice. The decoder holds an open descriptor so it
keeps reading safely, but the file is off the filesystem the moment the user
clicks Delete. The job itself disappears a few seconds later, when the decode
loop next checks `should_cancel`.

**One job at a time.** `MAX_CONCURRENT_JOBS=1`. On CPU, two concurrent
transcriptions finish later than the same two run back to back, because they
contend for the same vector units and thrash cache. A visible queue position
is a better experience than two jobs that both crawl.

**One thread per physical core.** Not per logical core, and not CTranslate2's
default. This measured as the single biggest performance lever — see the
numbers in [HANDOVER.md](HANDOVER.md). `default_cpu_threads()` counts unique
`(physical id, core id)` pairs in `/proc/cpuinfo`, then clamps to any cgroup
CPU quota and the scheduler affinity mask, so a `--cpus` limit is honoured.

**Silero VAD is on by default.** Call recordings are full of silence and hold
music. VAD both speeds decoding up substantially and suppresses the text
Whisper hallucinates over dead air. `condition_on_previous_text=False` is set
for the same reason — carrying decoder context across a silent gap is the main
cause of repetition loops.

**Stereo channel split instead of diarisation.** pyannote needs a gated
HuggingFace token and is far too slow on CPU. If a recording has each party on
their own channel, splitting it gives perfect speaker labels for the price of
a second decode pass. The split uses ffmpeg's `pan` filter rather than
`channelsplit`, because plenty of call recorders emit two channels with no
declared layout and `channelsplit` refuses those.

**The UI polls; it does not use SSE.** An SSE stream holds a TCP connection
open, and HTTP/1.1 browsers cap at six per origin. With several jobs running,
held-open streams starve the uploads and transcript fetches. An 800 ms poll on
a job that takes minutes costs nothing. An SSE endpoint was written and then
deliberately removed — don't put it back without solving the connection cap.

**Progress is per segment.** faster-whisper yields segments as it decodes, and
progress is `segment.end / duration`. A file that produces one long segment
shows no movement until it finishes. Acceptable; finer progress would mean
reaching inside the decode loop.

## Things that will bite you

- `transcribe_file()` is blocking. Call it through `asyncio.to_thread`, as
  `jobs.py` does. Calling it directly from a coroutine freezes the whole
  server, including the health check.
- The job store has no lock. It is only mutated from the event loop and from
  attribute writes in the worker thread, both of which are atomic enough under
  the GIL for what they do. If you add read-modify-write logic across both,
  add a lock.
- `Job.progress` is written from the worker thread via a `setattr` lambda.
  Keep it a single attribute assignment.
- Docker publishes ports with its own iptables rules, which bypass `ufw`. A
  `ufw deny` will not close port 8080. Use `BIND_ADDR` or the `DOCKER-USER`
  chain.
- `navigator.clipboard` does not exist outside a secure context, so over plain
  HTTP on a LAN address the copy button needs the `document.execCommand`
  fallback in `app.js`. Do not "simplify" that away.
