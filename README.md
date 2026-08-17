# local-transription

Self-hosted call transcription for a helpdesk. Someone drops a recording on a
web page, gets the text back, and the audio is destroyed the moment it has
been transcribed. No accounts, no database, no files left behind.

Runs entirely on CPU with [faster-whisper]. Nothing is sent to a third party —
the only outbound request the service ever makes is downloading the model
weights on first start.

[faster-whisper]: https://github.com/SYSTRAN/faster-whisper

## Quick start

```bash
cp .env.example .env      # optional, every value has a default
docker compose up -d --build
```

Then open <http://127.0.0.1:8080>.

First start downloads ~1.6 GB of model weights into a named volume and takes
about a minute. Restarts after that are a few seconds. Watch it with:

```bash
docker compose logs -f
```

## What happens to the audio

| Stage | Where it lives | How long |
|---|---|---|
| Upload in flight | tmpfs (RAM), `mode=0700` | Seconds |
| Decoding | tmpfs, as a 16 kHz mono wav | Length of the job |
| After transcription | Deleted | — |
| Transcript | Process memory only | `RESULT_TTL_MINUTES`, default 30 |

Nothing is written to a disk-backed volume except the model weights. Restart
the container and every transcript is gone. **Delete** on a card removes it
immediately; on a job that is still decoding it unlinks the audio right away,
so the recording is off the filesystem before the decoder has even stopped.

Filenames and transcript text are never written to the log.

## Configuration

Everything is environment variables — see [`.env.example`](.env.example) for
the annotated list. The ones that matter:

| Variable | Default | Notes |
|---|---|---|
| `WHISPER_MODEL` | `large-v3-turbo` | See the table below |
| `WHISPER_CPU_THREADS` | `0` | 0 = one thread per physical core |
| `WHISPER_LANGUAGE` | *(autodetect)* | Set `en` to skip detection |
| `MAX_CONCURRENT_JOBS` | `1` | Leave at 1 on CPU |
| `MAX_UPLOAD_MB` | `500` | |
| `RESULT_TTL_MINUTES` | `30` | How long a transcript survives in RAM |
| `TMPFS_SIZE` | `4g` | Must fit the largest upload plus its wav |

## Performance

CPU-only transcription is slow, and throughput is the thing that decides
whether this is usable. Measured on a 12-core / 24-thread Zen 5, int8, clean
speech:

| Model | Accuracy | Throughput | 1-hour call |
|---|---|---|---|
| `large-v3-turbo` | Near large-v3, multilingual | 1.85x realtime | ~32 min |
| `distil-large-v3` | Good, English only | 2.43x realtime | ~25 min |
| `small.en` | Serviceable, English only | 2.29x realtime | ~26 min |
| `large-v3` | Best | under 1x | Not viable |

`distil-large-v3` is both faster and more accurate than `small.en`, so
`small.en` is only worth reaching for on a memory-constrained box.

Two things matter more than the model choice:

- **Thread count.** SMT siblings contend for the same vector units, so one
  thread per *physical* core is roughly 25% faster than one per logical core,
  and both beat CTranslate2's own default by a wide margin. The service works
  this out at startup and honours any container CPU limit; `/api/health`
  reports what it settled on.
- **VAD.** Silero VAD strips silence and hold music before decoding. On real
  call recordings that is often a third of the file, and it also suppresses
  the hallucinated text Whisper otherwise produces over dead air.

Benchmark your own VM before committing to a model:

```bash
docker run --rm \
  -v "$PWD/samples:/s" -v local-transription_whisper-models:/models \
  local-transription:latest python -u /srv/tools/bench.py /s/your-call.wav
```

Throughput scales with core count. A 4-core VM will land under realtime on
`large-v3-turbo` — start at `distil-large-v3` there and measure.

## Speaker separation

Tick **Separate the two speakers** and, if the upload has two channels, each
channel is transcribed on its own and the results are merged in timestamp
order as *Speaker A* and *Speaker B*. That gives perfect speaker labels with
no diarisation model, which matters because pyannote on CPU is punishingly
slow.

This only works on genuine two-track recordings where each party has their own
channel. Check a sample first:

```bash
ffprobe -v error -select_streams a:0 -show_entries stream=channels \
  -of csv=p=0 recording.wav
```

If that prints `1`, the recording is mixed and the checkbox is ignored — you
get a normal transcript with no speaker labels. Splitting roughly doubles the
processing time, so it is opt-in.

## API

The web UI is a thin client over these:

| Method | Path | |
|---|---|---|
| `POST` | `/api/jobs` | multipart `file`, optional `speaker_split=true` → `202 {"id"}` |
| `GET` | `/api/jobs/{id}` | Status, progress, queue position |
| `GET` | `/api/jobs/{id}/transcript` | `?fmt=txt\|srt\|vtt\|json`, `&timestamps=true`, `&download=true` |
| `DELETE` | `/api/jobs/{id}` | Cancel and purge immediately |
| `GET` | `/api/health` | Model, device, thread count, limits |

## Deploying somewhere real

The compose file binds to `127.0.0.1:8080` deliberately. Before anyone uploads
an actual customer call:

- Put TLS in front of it. Caddy or nginx on the same host is enough; change
  the port mapping to `8080:8000` and proxy to it rather than exposing the
  container directly.
- There is no authentication. Anyone who can reach the port can upload and can
  read any transcript whose job ID they know — IDs are 128-bit random, but the
  right control is network access, not obscurity. Keep it on an internal VLAN
  or behind your existing SSO proxy.
- Set `TMPFS_SIZE` to something the VM can actually spare in RAM.
- Raise the proxy's upload body limit to match `MAX_UPLOAD_MB`.

## Deliberately not included

- **Diarisation for mono recordings.** pyannote needs a gated HuggingFace
  token and is far too slow on CPU. Stereo channel split is the substitute.
- **Storage, search, history.** The point is that nothing is kept.
- **Summarisation.** Would mean a second model competing for the same cores.
  The `json` transcript export is there if you want to feed something else.

## Layout

```
app/
  config.py      env parsing, CPU topology detection
  audio.py       ffprobe/ffmpeg: probe, normalise, channel split
  transcribe.py  faster-whisper wrapper (blocking, runs in a thread)
  jobs.py        in-memory job store, queue, workers, purge loop
  formats.py     txt / srt / vtt / json rendering
  main.py        FastAPI routes
  static/        single-page UI, no dependencies
tools/bench.py   throughput benchmark
```
