"""Build an edit decision list (EDL) from a transcript: cut dead air, fillers, and bad takes.

Cut points come from the AUDIO, not just the transcript: Whisper's word timings are often off by
100-300 ms (word ends marked early, pauses folded into the previous word), which clips words and
leaves gaps. So every segment is trimmed to where the voice actually is, and every cut lands in a
real quiet moment.

Writes work/<clip>/edl.json, which render.py consumes.

    python tools/plan.py work/clip                       # auto: tighten pauses + drop fillers
    python tools/plan.py work/clip --drop 0-14,88-120    # also cut word ranges (retakes, rambles)
    python tools/plan.py work/clip --keep 40-52,0-20     # keep ONLY these ranges, in this order (reorder)
    python tools/plan.py work/clip --max-gap 0.25        # punchier pacing
    python tools/plan.py work/clip --max-shot 2.0        # split long takes into ~2s jump cuts
"""
import argparse
import json
import re
import wave
from pathlib import Path

import numpy as np

FILLERS = {"um", "uh", "uhm", "umm", "erm", "er", "ah", "hmm", "mm", "mhm"}
HOP = 0.01  # loudness envelope resolution (s)


def parse_ranges(s):
    """'0-3,7' -> [(0, 3), (7, 7)] in the given order."""
    out = []
    for part in filter(None, (s or "").split(",")):
        a, _, b = part.strip().partition("-")
        out.append((int(a), int(b or a)))
    return out


def norm(w):
    return re.sub(r"[^\w']", "", w.lower())


# ---------- audio: where is the voice? ----------

def voice_envelope(wd, wav=None, thr=None):
    """Per-10ms loudness (dB) of the 16 kHz mono track, and a voiced/unvoiced mask.
    thr: reuse a threshold measured on the raw footage (the QA pass checks the edit on the same scale)."""
    with wave.open(str(wav or wd / "audio16k.wav"), "rb") as wf:
        sr = wf.getframerate()
        a = np.frombuffer(wf.readframes(wf.getnframes()), np.int16).astype(np.float32) / 32768.0
    hop, win = int(sr * HOP), int(sr * 0.03)
    n = max(1, (len(a) - win) // hop + 1)
    idx = np.arange(win)[None, :] + hop * np.arange(n)[:, None]
    rms = np.sqrt(np.mean(a[np.minimum(idx, len(a) - 1)] ** 2, axis=1))
    db = 20 * np.log10(rms + 1e-7)
    noise, loud = np.percentile(db, 10), np.percentile(db, 95)
    # Breaths and room noise between phrases sit ~15 dB above true silence, so the bar is ~40% of
    # the way from silence to speech - not just "above silence".
    if thr is None:
        thr = max(noise + 10, noise + 0.42 * (loud - noise))
    voice_envelope.last_thr = float(thr)
    voiced = db > thr
    # Hangover: 40 ms after the voice drops so soft endings ("-s", "-ts") survive - but no more:
    # dead air after the last word should be gone almost instantly.
    hang = 4
    v = voiced.copy()
    for k in range(1, hang + 1):
        v[k:] |= voiced[:-k]
    return db, v


def voiced_spans(v, a, b):
    """Voiced intervals (seconds) inside [a, b]."""
    i0, i1 = max(0, int(a / HOP)), min(len(v), int(b / HOP) + 1)
    out, start = [], None
    for i in range(i0, i1):
        if v[i] and start is None:
            start = i
        elif not v[i] and start is not None:
            out.append([start * HOP, i * HOP])
            start = None
    if start is not None:
        out.append([start * HOP, i1 * HOP])
    return out


def quietest(db, a, b):
    """Time of the quietest 10 ms frame in [a, b] - the best place to put a cut."""
    i0, i1 = max(0, int(a / HOP)), min(len(db), int(b / HOP) + 1)
    if i1 <= i0:
        return (a + b) / 2
    return (i0 + int(np.argmin(db[i0:i1]))) * HOP


# ---------- text: where are the phrase boundaries? ----------

def phrase_breaks(words, db):
    """Indices i where a phrase ends after word i (punctuation or an audible pause)."""
    br = set()
    floor = np.percentile(db, 30) if db is not None else None
    for i, w in enumerate(words[:-1]):
        nxt = words[i + 1]
        gap = nxt["start"] - w["end"]
        quiet = False
        if db is not None:
            sl = db[int(w["end"] / HOP):int(nxt["start"] / HOP) + 1]
            quiet = len(sl) > 0 and float(sl.min()) < floor
        if w["w"][-1:] in ".,?!;:" or gap >= 0.25 or (gap >= 0.12 and quiet):
            br.add(i)
    br.add(len(words) - 1)
    return br


def snap_range(a, b, breaks, n, grow=True, reach=4):
    """Move a range's ends onto phrase boundaries (within `reach` words). grow=True prefers widening."""
    starts = {0} | {i + 1 for i in breaks if i + 1 < n}

    def best(x, cands, prefer_lower):
        near = [c for c in cands if abs(c - x) <= reach]
        if not near:
            return x
        return min(near, key=lambda c: (abs(c - x), (c > x) if prefer_lower else (c < x)))

    na = best(a, starts, prefer_lower=grow)
    nb = best(b, breaks, prefer_lower=not grow)
    return (na, nb) if na <= nb else (a, b)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("workdir")
    ap.add_argument("--drop", default="", help="word index ranges to cut, e.g. 0-14,88-120")
    ap.add_argument("--keep", default="", help="keep only these word ranges, in this order (can reorder)")
    ap.add_argument("--max-gap", type=float, default=0.4, help="silences longer than this get cut (s)")
    ap.add_argument("--max-shot", type=float, default=0.0, help="split segments longer than this (s); 0 = off")
    ap.add_argument("--lead", type=float, default=0.03, help="kept before the voice starts (s)")
    ap.add_argument("--tail", type=float, default=0.04, help="kept after the voice ends (s)")
    ap.add_argument("--no-snap", action="store_true", help="don't move keep/drop ranges onto phrase boundaries")
    ap.add_argument("--keep-fillers", action="store_true")
    args = ap.parse_args()

    wd = Path(args.workdir)
    t = json.loads((wd / "transcript.json").read_text(encoding="utf-8"))
    words, dur = t["words"], t["probe"]["duration"]
    n = len(words)
    db, v = voice_envelope(wd) if (wd / "audio16k.wav").exists() else (None, None)
    breaks = phrase_breaks(words, db) if n else set()

    # ---- which words, in which order ----
    if args.keep:
        order = [(max(a, 0), min(b, n - 1)) for a, b in parse_ranges(args.keep) if a <= b and a < n]
        if not args.no_snap:
            order = [snap_range(a, b, breaks, n, grow=True) for a, b in order]
        seen, fixed = set(), []
        for a, b in order:  # snapping can make ranges overlap; never play a word twice
            idx = [i for i in range(a, b + 1) if i not in seen]
            if idx:
                fixed.append((idx[0], idx[-1]))
                seen.update(range(idx[0], idx[-1] + 1))
        order = fixed
    else:
        order = [(0, n - 1)] if n else []
    kept_set = {i for a, b in order for i in range(a, b + 1)}
    drops = parse_ranges(args.drop)
    if drops and not args.no_snap:
        drops = [snap_range(a, b, breaks, n, grow=False, reach=3) for a, b in drops]
    dropped = {i for a, b in drops for i in range(a, b + 1)}
    dropped |= set(range(n)) - kept_set
    if not args.keep_fillers:
        dropped |= {w["i"] for w in words if norm(w["w"]) in FILLERS}

    # ---- runs of consecutive kept words (break on dropped words / range boundaries) ----
    runs = []
    for a, b in order:
        cur = []
        for w in words[a:b + 1]:
            if w["i"] in dropped:
                if cur:
                    runs.append(cur)
                    cur = []
                continue
            cur.append(w)
        if cur:
            runs.append(cur)

    def limit(idx, direction):
        # Where a neighbouring DROPPED word takes over. Whisper usually butts word timings together
        # (next.start == this.end) even when the voice runs on, so don't trust that boundary: put the
        # cut at the quietest moment between the end of our word and well into the dropped one.
        j = idx + direction
        if not (0 <= j < n and j in dropped):
            return 0.0 if direction < 0 else dur
        me, other = words[idx], words[j]
        if direction > 0:
            a, b = me["end"], min(max(other["start"] + 0.3, me["end"] + 0.1), other["end"], me["end"] + 0.45)
            return quietest(db, a, b) if db is not None and b > a else other["start"]
        a, b = max(other["start"], other["end"] - 0.3, me["start"] - 0.45), me["start"]
        return quietest(db, a, b) if db is not None and b > a else other["end"]

    segs = []
    for r in runs:
        lo = max(limit(r[0]["i"], -1), r[0]["start"] - 0.3, 0.0)
        hi = min(limit(r[-1]["i"], +1), r[-1]["end"] + 0.45, dur)
        if lo >= hi:
            continue
        if v is None:  # no audio analysis available: fall back to word timings
            pieces = [[max(lo, r[0]["start"] - args.lead), min(hi, r[-1]["end"] + args.tail)]]
        else:
            spans = voiced_spans(v, lo, hi)
            pieces = []
            for s, e in spans:
                # Silence at a phrase break is cut once it's longer than max_gap; a dip INSIDE a
                # phrase only from 0.2 s, so the natural gaps between quick words aren't chopped.
                at_break = any(w["i"] in breaks and pieces and pieces[-1][1] - 0.15 <= w["end"] <= s + 0.15
                               for w in r)
                gap_ok = args.max_gap if at_break else max(args.max_gap, 0.2)
                if pieces and s - pieces[-1][1] < gap_ok:
                    pieces[-1][1] = e
                else:
                    pieces.append([s, e])
            # drop blips with no words in them (clicks, breaths, a cough)
            pieces = [p for p in pieces if any(w["end"] > p[0] and w["start"] < p[1] for w in r)
                      or p[1] - p[0] > 0.6]
            if not pieces:
                pieces = [[r[0]["start"], r[-1]["end"]]]
            for p in pieces:
                p[0] = max(lo, p[0] - args.lead)
                p[1] = min(hi, p[1] + args.tail)

        # assign words to pieces (by overlap; strays go to the nearest piece)
        assigned = [[] for _ in pieces]
        for w in r:
            ov = [max(0.0, min(w["end"], p[1]) - max(w["start"], p[0])) for p in pieces]
            k = int(np.argmax(ov)) if max(ov) > 0 else int(np.argmin(
                [min(abs(w["start"] - p[1]), abs(w["end"] - p[0])) for p in pieces]))
            assigned[k].append(w["i"])
        for p, ws in zip(pieces, assigned):
            if ws:
                segs.append({"start": p[0], "end": p[1], "words": ws})

    # ---- split long takes into jump cuts at the quietest point between two words ----
    if args.max_shot:
        out = []
        for sg in segs:
            cur_start, cur_words = sg["start"], []
            for k, i in enumerate(sg["words"]):
                cur_words.append(i)
                last = k == len(sg["words"]) - 1
                if not last and words[i]["end"] - cur_start > args.max_shot and (i in breaks or
                        words[i]["end"] - cur_start > args.max_shot * 1.6):
                    nxt = words[sg["words"][k + 1]]
                    cut = quietest(db, words[i]["end"], max(nxt["start"], words[i]["end"] + 0.02)) \
                        if db is not None else (words[i]["end"] + nxt["start"]) / 2
                    out.append({"start": cur_start, "end": cut, "words": cur_words})
                    cur_start, cur_words = cut, []
            if cur_words:
                out.append({"start": cur_start, "end": sg["end"], "words": cur_words})
        segs = out

    segs = [s for s in segs if s["end"] - s["start"] > 0.12]
    for s in segs:
        s["start"], s["end"] = round(s["start"], 3), round(s["end"], 3)

    new_dur = sum(s["end"] - s["start"] for s in segs)
    edl = {"source": t["source"], "settings": vars(args), "dropped_words": sorted(dropped), "segments": segs,
           "voice_thr_db": getattr(voice_envelope, "last_thr", None)}
    (wd / "edl.json").write_text(json.dumps(edl, indent=1), encoding="utf-8")
    print(f"{len(segs)} segments, {dur:.1f}s -> {new_dur:.1f}s "
          f"({len(dropped)} words dropped) -> {wd / 'edl.json'}")


if __name__ == "__main__":
    main()
