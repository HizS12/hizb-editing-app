# Hizb Editing App — an AI video editor for UGC, built on Claude Code

Upload a raw talking-head clip from your phone, get back a finished short-form video:
dead air cut to the millisecond, retakes removed, captions, punch-in jump cuts, brand logos,
pop-ups — or the **entire edit of an example video copied onto your footage**.

It runs on your own laptop (GPU + your Claude subscription), and you use it from your phone through a
permanent web app. No editing software, no timeline.

## What it does

- **Cuts on the audio, not the transcript.** Every cut lands in a real quiet moment ~40 ms after you
  stop talking. Pauses inside sentences are tightened without chopping words.
- **Claude makes the editorial calls.** Picks the hook, keeps the last clean take of a retake, drops
  rambles, ends on the CTA.
- **Copy a video.** Give it any example (a viral TikTok, a competitor's ad). It breaks the example down —
  hook, beat-by-beat structure, cut rhythm, punch-in zooms, caption font/size/colour, text overlays —
  cuts the example's pop-up graphics out of its frames (at their exact position, moving clips as video),
  and rebuilds your raw clip the same way. Styles are saved and reusable.
- **Brand logos pop up** when you say a brand ("open up TikTok" → TikTok logo), from Simple Icons or the
  brand's own site.
- **Checks its own work before you see it:** re-listens to the edit for clipped words and leftover dead
  air (and repairs genuinely clipped cuts against the raw waveform), scans every cut for broken frames,
  and has Claude look at frames around each cut and overlay.
- **Phone app:** batch upload, chat to fix an edit ("bigger captions", "cut the part about shipping" —
  only that changes, as a new version), push notifications when an edit is ready, settings, your own
  music and proof screenshots.

## How it works

```
phone (PWA on Vercel) ──► Vercel: /api/backend  ── "where is the laptop right now?"
        │                                           (laptop re-registers its tunnel URL on every restart)
        └──────────────► laptop (FastAPI via Cloudflare tunnel, PIN-protected)
                            transcribe  faster-whisper large-v3-turbo on the GPU
                            decide      Claude Code CLI, headless (`claude -p`, no tools) → JSON edit plan
                            cut         tools/plan.py   (voice envelope, phrase-boundary snapping)
                            render      tools/render.py (ffmpeg filters → NVENC encode)
                            check       tools/qa.py     (re-transcribe, dead air, broken frames) + visual QA
```

| Piece | File |
|---|---|
| Transcription (word timestamps, keeps phone-audio gaps so lips stay in sync) | `tools/transcribe.py` |
| Cut planner (audio-based cut points, retakes/reorders, jump-cut splitting) | `tools/plan.py` |
| Renderer (frame-exact segments, punch-ins, captions, overlays, logos, music, GPU encode) | `tools/render.py` |
| Example-video analysis → reusable style recipe | `tools/analyze_style.py` |
| Self-checks and clip repair | `tools/qa.py` |
| Job queue, Claude decisions, chat fixes, notifications | `app/worker.py`, `app/prefs.py` |
| Phone app + API | `app/server.py`, `app/static/` |
| Permanent link front door | `vercel-app/` |
| Claude Code agent + `/ugc-edit` skill (use it from the terminal too) | `.claude/` |

## Run it yourself (Windows + NVIDIA GPU)

```powershell
powershell -ExecutionPolicy Bypass -File setup.ps1     # Python venv, faster-whisper, ffmpeg
claude                                                  # log in to Claude Code once (your subscription)
.\"Start UGC Phone App.cmd"                             # starts the app + a Cloudflare tunnel
```

Open `http://localhost:8765/pair` for the QR code and your PIN. Optional: deploy `vercel-app/` to your
own Vercel project (`deploy-vercel.ps1`) for a permanent link — see `PHONE-SETUP.md`.

Also needed: `cloudflared.exe` in `tools/bin/` (public link), and for GPU encoding on older NVIDIA
drivers an ffmpeg 7.1 build in `tools/bin/gpu/` (filters run in ffmpeg 9, frames are piped to 7.1's NVENC).

## Capacity

One laptop renders one edit at a time (others queue). On an RTX 4060 laptop a 3-minute raw clip takes
roughly 2–4 minutes end to end; a 1-minute clip about 1–2. In practice the limit is the Claude plan's
usage cap, not the GPU. It's built for one creator (one PIN, shared job list); a team would need
per-user accounts and more render workers.

## Credits

[faster-whisper](https://github.com/SYSTRAN/faster-whisper) · [FFmpeg](https://ffmpeg.org) ·
[Claude Code](https://claude.com/claude-code) · [Simple Icons](https://simpleicons.org) (CC0) ·
fonts from [Google Fonts](https://fonts.google.com) (OFL) · [cloudflared](https://github.com/cloudflare/cloudflared) ·
[Vercel](https://vercel.com). Brand names and logos belong to their owners.
