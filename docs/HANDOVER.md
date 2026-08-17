# Handover

State of the project as of **17 August 2026**. Written so this can be picked
up cold, by someone who has forgotten every decision in it.

For usage see [../README.md](../README.md). For internals and the reasoning
behind them see [ARCHITECTURE.md](ARCHITECTURE.md).

## Where it stands

Working and tested end to end, running locally on Docker. Not deployed to a VM
yet, and not yet pointed at a real call recording — every test so far used
synthetic audio built from a public-domain speech clip.

**Currently bound to `127.0.0.1` only.** LAN access was tested and worked, then
deliberately closed once testing finished. Set `BIND_ADDR=0.0.0.0` in `.env` to
reopen it; there is no authentication, so that bind address is the only thing
controlling who can use it.

**Nothing about this is online.** No GitHub remote, no hosting, no external
services. Local git only, two commits plus this one. Keep it that way unless
someone says otherwise.

### Built and verified

| Capability | Status |
|---|---|
| Upload via web UI or API | Works |
| Transcription on CPU, no GPU anywhere | Works |
| Audio destroyed after transcription | Verified — tmpfs empty after every run |
| Transcript RAM-only, TTL purge | Works, 30 min default |
| Serialised queue with position | Verified with 3 concurrent uploads |
| Cancel a queued job | Instant |
| Cancel a decoding job | Audio unlinked instantly, job gone in ~16 s |
| Stereo channel split → Speaker A/B | Verified, merged in timestamp order |
| txt / srt / vtt / json export | All correct, download headers correct |
| Rejects unsupported and empty files | 415 / 400 |
| No-speech audio | 0 segments, no hallucinated text |
| LAN access from another device | Verified, then closed — loopback only now |
| Clipboard fallback on plain HTTP | Implemented, syntax-checked, not clicked |

### Not verified

- **The UI has never been looked at in a browser.** No browser tooling was
  available in the session that built it. Every endpoint it calls is tested,
  the JS parses, and every `id`/class it references exists in the HTML — but
  nobody has seen it render. Check this first.
- **No real call recording has been through it.** All test audio was a looped
  JFK clip, clean and single-speaker. Real calls are noisier, cross-talk, phone
  codecs, and will be both slower and less accurate than the numbers below.
- **The stereo split has only been tested on a synthetic two-track file**, not
  on output from an actual call recorder.

## Measurements

All on the dev box: **AMD Ryzen AI 9 HX 370, 12 cores / 24 threads, 93 GB RAM**,
Docker 29.5.3, Compose v5.1.4. int8 quantisation throughout. A target VM will
almost certainly be slower — throughput tracks physical core count closely.

### Thread count — the biggest lever found

60 s clip, `large-v3-turbo`, beam 1:

| `cpu_threads` | Throughput |
|---|---|
| CTranslate2 default (`0` passed through) | 1.27x realtime |
| 12 (physical cores) | **2.06x realtime** |
| 24 (logical cores) | 1.57x realtime |

SMT siblings contend for the same vector units, so one thread per *physical*
core wins. The service now derives this itself; `/api/health` reports what it
chose. This was worth ~45% and cost nothing.

### Models

60 s clip, 12 threads, beam 5:

| Model | Throughput | Notes |
|---|---|---|
| `large-v3-turbo` | 1.85x | Default. Multilingual, near large-v3 accuracy |
| `distil-large-v3` | 2.43x | English only. Faster *and* better than small.en |
| `small.en` | 2.29x | Only worth it if RAM-constrained |
| `large-v3` | under 1x | Not viable on CPU |

Beam size 5 vs 1 on turbo was under 10% difference, so beam 5 stays.

### Realistic call timings

Synthetic calls at ~65% speech density, 35% silence — VAD strips the silence
before decoding, which is why these beat the raw figures above:

| Call length | Time to transcript | Throughput |
|---|---|---|
| 5 min | 1 min 45 s | 2.87x |
| 10 min | 3 min 30 s | 2.89x |
| 1 hour | ~21 min (extrapolated) | — |

Scales linearly. Speaker split roughly doubles these. Model load adds ~65 s on
the very first start (1.6 GB download) and a few seconds on later restarts.

## Open questions

These were asked during the build and never resolved. They change decisions.

1. **What are the target VM's specs?** Everything above is a 12-core Zen 5.
   On 4 cores expect roughly a third of the throughput — around realtime,
   meaning a 10-minute call takes about 10 minutes. If the VM is small, switch
   the default to `distil-large-v3` and re-benchmark with `tools/bench.py`.
2. **Are the real recordings stereo or mono?** Never confirmed. Decides
   whether the speaker-split feature is useful or dead weight. Check with:
   `ffprobe -v error -select_streams a:0 -show_entries stream=channels -of csv=p=0 file.wav`
3. **Is the call content regulated?** Asked, not answered. Architecturally
   nothing changes — it is already zero-retention — but it decides whether TLS
   and an access log policy are mandatory rather than nice to have.
4. **What volume per day, and how many people uploading at once?** Decides
   whether one worker is enough and whether the queue needs to be smarter.
5. **Will the host get a static IP or hostname?** It is currently on DHCP over
   Wi-Fi, so the address people bookmark will eventually move.

## Backlog

Roughly in the order it would matter.

- **Look at the UI in a browser.** Cheapest possible task, highest chance of
  finding something.
- **Run a genuine call recording through it** and judge the transcript quality
  against the model choice. Accents and phone-codec audio are the real test.
- **Static IP or a DNS name** for the host before anyone bookmarks it.
- **TLS**, if uploads will cross Wi-Fi or anything untrusted. One Caddy
  container in front, `BIND_ADDR=127.0.0.1`, proxy to `127.0.0.1:8080`, raise
  the proxy body limit past `MAX_UPLOAD_MB`.
- **Re-benchmark on the real VM** and set `WHISPER_MODEL` from the result.
- **Pin `WHISPER_LANGUAGE=en`** if the calls are always English. Skips
  detection and avoids the occasional wrong-language transcript on noisy audio.

Deliberately *not* on the backlog, and why:

- **Diarisation for mono recordings** — pyannote is gated behind a HuggingFace
  token and far too slow on CPU. Revisit only if a GPU appears.
- **Summaries / action items** — would mean a second model competing for the
  same cores. The `json` export exists so something else can do it.
- **Accounts, history, search** — the point is that nothing is kept. Adding
  any of these means adding a database, which changes the whole design.

## Working on it

```bash
# rebuild and restart after a code change
docker compose up -d --build

# watch it
docker compose logs -f

# is it up, and what did it pick for threads?
curl -s http://127.0.0.1:8080/api/health

# benchmark models on this box
docker run --rm \
  -v "$PWD/samples:/s" -v local-transription_whisper-models:/models \
  local-transription:latest python -u /srv/tools/bench.py /s/call.wav

# confirm no audio is lingering
docker exec -u root transcriber ls -A /tmp/transcribe
```

`samples/` is gitignored and holds scratch test audio. Nothing in the app
reads from it — it exists for benchmarking and manual testing.

There is no test suite. Verification so far has been manual `curl` against a
running container, which is what the table at the top of this document
records. If this grows, that is the first gap to close.

## Troubleshooting

**`PermissionError: /tmp/transcribe` on startup.** The tmpfs mount lost its
`uid=10001,gid=10001` options and landed root-owned. Check the `tmpfs:` block
in `docker-compose.yml` against the `scribe` uid in the `Dockerfile`.

**First start hangs for a minute.** It is downloading 1.6 GB of weights into
the `whisper-models` volume. `docker compose logs -f` shows the HuggingFace
requests. Only happens once per volume.

**Everything is slower than the numbers above.** Check
`curl -s /api/health | grep cpu_threads`. If it does not match the physical
core count, `/proc/cpuinfo` parsing or a cgroup CPU limit is clamping it.

**Port 8080 is open despite a `ufw deny`.** Expected. Docker's iptables rules
bypass ufw. Use `BIND_ADDR=127.0.0.1` or the `DOCKER-USER` chain.

**Copy button does nothing.** Secure-context problem — see the fallback in
`app/static/app.js`. If it broke, that fallback was removed or the browser
blocked `execCommand` too.

**Transcript is repetitive nonsense.** Whisper hallucinating over silence.
Confirm `WHISPER_VAD=true` and that `condition_on_previous_text=False` is
still set in `transcribe.py`.
