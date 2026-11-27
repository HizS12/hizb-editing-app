# UGC Video Agent

Local, free pipeline for editing UGC / talking-head clips with Claude Code.
Transcription: faster-whisper on the GPU (RTX 4060, falls back to CPU). Rendering: ffmpeg 9
(bundled in `tools/bin/`, NVENC when available).

## Layout
- `inbox/` — raw footage. Read-only: never edit or delete originals.
- `work/<clip>/` — transcript.txt/json, edl.json, captions.ass, check/ frames. Disposable.
- `out/` — finished renders.
- `assets/music/` — royalty-free tracks the user has provided.
- `tools/` — transcribe.py → plan.py → render.py (see `--help` on each).

## How to edit
Use the `/ugc-edit` skill or the `ugc-editor` subagent (`.claude/agents/ugc-editor.md`); it
holds the editing workflow and UGC style rules. Always run Python via `.venv\Scripts\python.exe`.

## Phone app
`app/server.py` (FastAPI, port 8765) + `app/static/index.html`: the user uploads from their
phone, `app/worker.py` runs transcribe → `claude -p --tools ""` (decisions as JSON only, no
tools) → plan → render, one job at a time. Jobs are JSON in `work/jobs/`. API needs the key in
`app/secret.txt`. Start with `Start UGC Phone App.cmd`; phone setup in `PHONE-SETUP.md`.

Setup on a fresh machine: `powershell -ExecutionPolicy Bypass -File setup.ps1`.
