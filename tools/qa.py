"""Automatic checks on a rendered video - run after every render, before anyone sees it.

    python tools/qa.py work/clip out/clip_edit.mp4

1. Dead air: measures every silence left in the output (from the audio, not the transcript).
2. Clipped words: re-transcribes the output and compares it to the words the EDL meant to keep;
   a word missing right at a cut means the cut clipped it.
Writes work/<clip>/qa.json and prints a summary.
"""
import argparse
import difflib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plan  # noqa: E402
from common import WORK, ffmpeg  # noqa: E402

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def tok(w):
    return re.sub(r"[^a-z0-9']", "", w.lower())


def dead_air(out: Path, tmp: Path, min_gap=0.2, thr=None, gain_db=0.0):
    """Silences left in the output. thr/gain_db: the raw footage's voice threshold, shifted by how
    much louder the render is (loudness normalisation), so both are judged on the same scale."""
    wav = tmp / "qa16k.wav"
    subprocess.run([ffmpeg(), "-y", "-v", "error", "-i", str(out), "-vn", "-ac", "1", "-ar", "16000", str(wav)],
                   check=True, creationflags=NO_WINDOW)
    db, v = plan.voice_envelope(tmp, wav, thr=None if thr is None else thr + gain_db)
    gaps, start = [], None
    for i, on in enumerate(v):
        if not on and start is None:
            start = i
        elif on and start is not None:
            if (i - start) * plan.HOP >= min_gap and start > 0:  # ignore the very start
                gaps.append([round(start * plan.HOP, 2), round((i - start) * plan.HOP, 2)])
            start = None
    gaps.sort(key=lambda g: -g[1])
    return {"silences_over_0_2s": len(gaps), "longest": gaps[:5]}


def bad_frames(wd: Path, out: Path, speed=1.0):
    """Look at the frames right around every cut for broken ones (green/black/garbage). Returns the
    output times of bad frames. A broken render must never reach the user."""
    import numpy as np
    from concurrent.futures import ThreadPoolExecutor
    edl = json.loads((wd / "edl.json").read_text(encoding="utf-8"))
    times, t = [0.2], 0.0
    for sg in edl["segments"][:-1]:
        t += sg["end"] - sg["start"]
        times += [t / speed - 0.04, t / speed + 0.02, t / speed + 0.07]

    def grab(ts):
        p = subprocess.run([ffmpeg(), "-v", "error", "-ss", f"{max(ts, 0):.3f}", "-i", str(out), "-frames:v", "1",
                            "-vf", "scale=32:32,format=yuv444p", "-f", "rawvideo", "-"],
                           capture_output=True, creationflags=NO_WINDOW)
        a = np.frombuffer(p.stdout, np.uint8)
        if len(a) < 3 * 32 * 32:
            return ts, None
        y, u, v = a[:1024].mean(), a[1024:2048].mean(), a[2048:3072].mean()
        # Real footage sits near neutral chroma; all-zero chroma (green) or a blank frame is a broken frame.
        broken = abs(u - 128) > 45 or abs(v - 128) > 45 or y < 8
        return ts, broken

    with ThreadPoolExecutor(8) as pool:
        res = list(pool.map(grab, times[:200]))
    return [round(ts, 2) for ts, broken in res if broken]


def same_scale(wd: Path, out: Path):
    """Threshold from the raw footage + the level change the render applied (speech-level difference)."""
    edl = json.loads((wd / "edl.json").read_text(encoding="utf-8"))
    thr = edl.get("voice_thr_db")
    if thr is None or not (wd / "audio16k.wav").exists():
        return {}
    import numpy as np
    raw_db, raw_v = plan.voice_envelope(wd)
    tmp_wav = wd / "qa16k.wav"
    subprocess.run([ffmpeg(), "-y", "-v", "error", "-i", str(out), "-vn", "-ac", "1", "-ar", "16000", str(tmp_wav)],
                   check=True, creationflags=NO_WINDOW)
    out_db, _ = plan.voice_envelope(wd, tmp_wav)
    gain = float(np.percentile(out_db, 90) - np.percentile(raw_db[raw_v], 90))
    return {"thr": thr, "gain_db": gain}


def clipped_words(wd: Path, out: Path):
    """Words the EDL kept that are missing from the output, located at segment edges."""
    edl = json.loads((wd / "edl.json").read_text(encoding="utf-8"))
    words = json.loads((wd / "transcript.json").read_text(encoding="utf-8"))["words"]
    expected, where = [], []  # token, (segment index, position in segment)
    for si, sg in enumerate(edl["segments"]):
        for k, i in enumerate(sg["words"]):
            t = tok(words[i]["w"])
            if t:
                expected.append(t)
                where.append((si, k, len(sg["words"]), i))

    qd = WORK / out.stem
    subprocess.run([sys.executable, str(Path(__file__).parent / "transcribe.py"), str(out)],
                   check=True, capture_output=True, creationflags=NO_WINDOW)
    got = [tok(w["w"]) for w in json.loads((qd / "transcript.json").read_text(encoding="utf-8"))["words"]]
    got = [g for g in got if g]
    shutil.rmtree(qd, ignore_errors=True)

    sm = difflib.SequenceMatcher(a=expected, b=got, autojunk=False)
    missing = []
    for op, a0, a1, b0, b1 in sm.get_opcodes():
        if op in ("delete", "replace"):
            for j in range(a0, a1):
                si, k, n, wi = where[j]
                edge = "end" if k >= n - 2 else "start" if k <= 1 else None
                if edge:  # mid-segment misses are transcription noise, not clipping
                    missing.append({"word": words[wi]["w"], "word_index": wi, "segment": si, "edge": edge})
    return {"match": round(sm.ratio(), 3), "clipped": missing}


def repair_clips(wd: Path, clipped):
    """Confirm each flagged word against the RAW audio and extend only genuinely clipped cuts.

    Re-transcription misses words for reasons other than clipping (abrupt sentence ends, fast
    speech), so a flag only counts if the voice is still going right at the cut. Then the cut moves
    just past the point where that sound drops below the voice threshold - no further, so no dead
    air comes back. Returns the number of cuts changed (edl.json is updated in place)."""
    edl = json.loads((wd / "edl.json").read_text(encoding="utf-8"))
    thr = edl.get("voice_thr_db")
    if thr is None or not clipped:
        return 0
    db, _ = plan.voice_envelope(wd, thr=thr)
    H = plan.HOP
    segs, changed = edl["segments"], 0
    for c in {(c["segment"], c["edge"]): c for c in clipped}.values():
        sg = segs[c["segment"]]
        if c["edge"] == "end":
            i = int(sg["end"] / H)
            if db[i:i + 8].max() <= thr + 3:  # already quiet right after the cut: false alarm
                continue
            j = i + int(db[i:i + 8].argmax())  # step over the brief dip the cut sits in
            while j < min(len(db) - 1, i + 35) and db[j] > thr:
                j += 1
            new = (j + 3) * H
            nxt = segs[c["segment"] + 1] if c["segment"] + 1 < len(segs) else None
            if nxt and nxt["start"] < new <= nxt["start"] + 1 and nxt["start"] >= sg["start"]:
                new = min(new, nxt["start"])  # contiguous split: don't overlap the next piece
            if new > sg["end"] + 0.01:
                sg["end"], changed = round(new, 3), changed + 1
        else:
            i = int(sg["start"] / H)
            if db[max(0, i - 8):i + 1].max() <= thr + 3:
                continue
            j = max(0, i - 8) + int(db[max(0, i - 8):i + 1].argmax())
            while j > max(0, i - 35) and db[j] > thr:
                j -= 1
            new = max(0.0, (j - 3) * H)
            if new < sg["start"] - 0.01:
                sg["start"], changed = round(new, 3), changed + 1
    if changed:
        (wd / "edl.json").write_text(json.dumps(edl, indent=1), encoding="utf-8")
    return changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("workdir")
    ap.add_argument("out")
    ap.add_argument("--no-words", action="store_true", help="skip the re-transcription check")
    args = ap.parse_args()
    wd, out = Path(args.workdir).resolve(), Path(args.out).resolve()
    rep = {"dead_air": dead_air(out, wd, **same_scale(wd, out))}
    if not args.no_words:
        rep["words"] = clipped_words(wd, out)
    (wd / "qa.json").write_text(json.dumps(rep, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(rep, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
