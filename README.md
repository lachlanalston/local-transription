# local-transcription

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

It binds to loopback only, so nothing else on the network can reach it. To
open it to other devices, set `BIND_ADDR=0.0.0.0` in `.env` and read
[Network access and its limits](#network-access-and-its-limits) first — there
is no authentication.

First start downloads ~1.6 GB of model weights into a named volume and takes
about a minute. Restarts after that are a few seconds. Watch it with:

```bash
docker compose logs -f
```

## Installing on a server

Needs Docker Engine with the Compose plugin, and enough RAM for the model
(~2 GB) plus `TMPFS_SIZE` (4 GB by default). No GPU, no Python on the host.

```bash
# 1. Docker, if it is not already there (Debian/Ubuntu)
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker "$USER"   # log out and back in for this to take effect

# 2. Get the code
git clone https://github.com/lachlanalston/local-transcription.git
cd local-transcription

# 3. Configure
cp .env.example .env
# Set TMPFS_SIZE to something the box can spare in RAM. On a 4-core VM,
# also set WHISPER_MODEL=distil-large-v3 — see Performance below.

# 4. Build and start
docker compose up -d --build
docker compose logs -f            # first start pulls ~1.6 GB of weights
```

It listens on `127.0.0.1:8080` only. Reach it over an SSH tunnel:

```bash
ssh -L 8080:127.0.0.1:8080 user@server   # then open http://127.0.0.1:8080
```

To serve it to other people, put a reverse proxy in front of it rather than
setting `BIND_ADDR=0.0.0.0` — there is no authentication. See
[Network access and its limits](#network-access-and-its-limits).

Updating later:

```bash
git pull && docker compose up -d --build
```

Model weights live in the `whisper-models` named volume, so a rebuild does not
re-download them. `docker compose down` stops the service and keeps the volume;
`docker compose down -v` deletes the weights too.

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
| `BIND_ADDR` | `127.0.0.1` | `0.0.0.0` to expose it to the LAN |
| `BIND_PORT` | `8080` | |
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
  -v "$PWD/samples:/s" -v local-transcription_whisper-models:/models \
  local-transcription:latest python -u /srv/tools/bench.py /s/your-call.wav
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

## Network access and its limits

By default the service is bound to `127.0.0.1` and reachable only from the
host. Setting `BIND_ADDR=0.0.0.0` opens it to every device that can route to
the machine. Two things follow from doing that, and neither is a bug:

**There is no authentication.** Anyone who can route to the port can upload a
recording and can read any transcript whose job ID they know. Job IDs are
128-bit random, so they are not guessable, but the real control is network
reach — not obscurity. Keep it on a trusted internal network. If it needs to
face anything wider, put it behind your existing SSO or reverse proxy first.

**Plain HTTP means uploads cross the network unencrypted.** On a switched
office LAN that is usually accepted; over Wi-Fi, or anywhere you would not
send the recording as an email attachment, add TLS. Caddy or nginx on the same
host is enough — leave `BIND_ADDR=127.0.0.1`, point the proxy at
`127.0.0.1:8080`, and raise the proxy's request body limit to match
`MAX_UPLOAD_MB`.

Note that without TLS the browser refuses access to the clipboard API on a
non-localhost address. The **Copy transcript** button falls back to an older
selection-based copy, so it still works, but that fallback is the reason it
exists.

Also worth knowing: Docker publishes ports by writing its own iptables rules,
which bypass `ufw`. A `ufw deny` will not close this port. Restrict it with
`BIND_ADDR`, or with rules in Docker's `DOCKER-USER` chain.

Other deployment notes:

- Set `TMPFS_SIZE` to something the VM can actually spare in RAM.
- Uploads are capped at `MAX_UPLOAD_MB` (500 by default).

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
