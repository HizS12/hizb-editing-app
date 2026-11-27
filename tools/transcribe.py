"""Transcribe a clip locally with faster-whisper (word-level timestamps).

Writes work/<clip>/transcript.json and transcript.txt (numbered words, gaps marked).

    python tools/transcribe.py inbox/clip.mp4 [--model large-v3-turbo] [--language en]
"""
import argparse
import json
import os
import site
import sys
import wave
from pathlib import Path

import numpy as np

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

sys.path.insert(0, str(Path(__file__).parent))
from common import ffmpeg, probe, run, workdir_for  # noqa: E402


def add_cuda_dlls():
    # pip's nvidia-cublas / nvidia-cudnn wheels ship DLLs that Windows won't find on its own.
    for sp in site.getsitepackages():
        for sub in ("cublas", "cudnn", "cuda_nvrtc"):
            d = Path(sp) / "nvidia" / sub / "bin"
            if d.is_dir():
                os.add_dll_directory(str(d))
                os.environ["PATH"] = str(d) + os.pathsep + os.environ["PATH"]


def load_model(name, device):
    from faster_whisper import WhisperModel

    if device in ("auto", "cuda"):
        try:
            add_cuda_dlls()
            return WhisperModel(name, device="cuda", compute_type="float16"), "cuda"
        except Exception as e:  # no GPU / missing libs -> CPU
            if device == "cuda":
                raise
            print(f"CUDA unavailable ({e}); using CPU")
    return WhisperModel(name, device="cpu", compute_type="int8"), "cpu"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--model", default="large-v3-turbo")
    ap.add_argument("--language", default=None, help="e.g. en; auto-detect if omitted")
    ap.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    args = ap.parse_args()

    video = Path(args.video).resolve()
    wd = workdir_for(video)
    info = probe(video)
    if not info["has_audio"]:
        raise SystemExit("Clip has no audio track to transcribe.")

    wav = wd / "audio16k.wav"
    # async resample: phone audio has small gaps (dropped samples). Keep them as silence so every
    # word time here lines up with the video - otherwise cut points drift later in the clip and land
    # inside words.
    run([ffmpeg(), "-y", "-v", "error", "-i", video, "-vn", "-af", "aresample=async=1:first_pts=0",
         "-ac", "1", "-ar", "16000", wav])

    # Decode the WAV ourselves: faster-whisper's own decoder depends on a PyAV version that drifts.
    with wave.open(str(wav), "rb") as wf:
        audio = np.frombuffer(wf.readframes(wf.getnframes()), np.int16).astype(np.float32) / 32768.0

    def go(model):
        segs, meta = model.transcribe(audio, language=args.language, word_timestamps=True,
                                      vad_filter=False, condition_on_previous_text=False)
        return list(segs), meta

    model, used = load_model(args.model, args.device)
    print(f"Transcribing with {args.model} on {used}...")
    try:
        segments, meta = go(model)
    except RuntimeError as e:
        if used != "cuda":
            raise
        print(f"GPU transcription failed ({e}); retrying on CPU")
        model, used = load_model(args.model, "cpu")
        segments, meta = go(model)

    words = []
    for seg in segments:
        for w in seg.words or []:
            words.append({"i": len(words), "w": w.word.strip(), "start": round(w.start, 3),
                          "end": round(w.end, 3), "p": round(w.probability, 3)})

    data = {"source": str(video), "language": meta.language, "probe": info, "words": words}
    (wd / "transcript.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")

    # Human/agent-readable view: one line per sentence-ish chunk, with word indices and pauses.
    lines, cur, prev_end = [], [], 0.0
    for w in words:
        gap = w["start"] - prev_end
        # One line per phrase, so whoever picks cuts can see where sentences naturally break.
        if cur and (gap > 0.3 or cur[-1]["w"][-1:] in ".?!"):
            lines.append(cur)
            cur = []
        if gap > 0.6:
            lines.append(f"   ... pause {gap:.1f}s ...")
        cur.append(w)
        prev_end = w["end"]
    if cur:
        lines.append(cur)
    out = [f"# {video.name}  ({info['duration']:.1f}s, {info.get('width')}x{info.get('height')})", ""]
    for ln in lines:
        if isinstance(ln, str):
            out.append(ln)
        else:
            out.append(f"[{ln[0]['i']:>4}-{ln[-1]['i']:<4}] {ln[0]['start']:7.2f}s  "
                       + " ".join(w["w"] for w in ln))
    (wd / "transcript.txt").write_text("\n".join(out), encoding="utf-8")
    print(f"{len(words)} words -> {wd / 'transcript.txt'}")


if __name__ == "__main__":
    main()
