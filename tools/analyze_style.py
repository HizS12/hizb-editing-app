"""Analyze an example video's edit and turn it into a reusable style recipe.

    python tools/analyze_style.py example.mp4 [--name "Viral serum ad"]

Writes to work/<example>/: analysis.json (measured facts), sheet_XX.jpg (timestamped frame grids),
detail_X.jpg (larger frames for caption/text detail) and recipe.json (Claude's breakdown).
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from claude_util import ask_json  # noqa: E402
from common import ROOT, ffmpeg, probe, run, workdir_for  # noqa: E402

FONTS = ["Poppins Black", "Poppins ExtraBold", "Poppins", "Anton", "Bebas Neue", "Archivo Black",
         "Luckiest Guy", "Impact", "Arial Black", "Arial", "Segoe UI Black", "Bahnschrift", "Comic Sans MS"]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def font_cap_ratios():
    """Capital-letter height / ASS font size for each caption font, measured by rendering 'H'.
    Lets Claude report what it can see (cap height in px) and us convert that to an exact size."""
    cache = ROOT / "work" / "font_metrics.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    tmp = ROOT / "work" / "_fontprobe"
    tmp.mkdir(parents=True, exist_ok=True)
    fonts_dir = tmp / "fonts"
    if (ROOT / "assets" / "fonts").is_dir() and not fonts_dir.exists():
        import shutil
        shutil.copytree(ROOT / "assets" / "fonts", fonts_dir)
    ratios = {}
    for font in FONTS:
        (tmp / "h.ass").write_text(
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 1000\nPlayResY: 1000\n\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
            "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"Style: H,{font},400,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:00.00,0:00:01.00,H,,0,0,0,,H\n", encoding="utf-8")
        p = subprocess.run([ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "color=black:s=1000x1000:d=0.1",
                            "-vf", "subtitles=h.ass:fontsdir=fonts,format=gray", "-frames:v", "1",
                            "-f", "rawvideo", "-"], cwd=tmp, capture_output=True, creationflags=NO_WINDOW)
        if len(p.stdout) >= 1000 * 1000:
            img = np.frombuffer(p.stdout[:1000 * 1000], np.uint8).reshape(1000, 1000)
            rows = np.where(img.max(axis=1) > 128)[0]
            if len(rows):
                ratios[font] = round(float(rows[-1] - rows[0] + 1) / 400, 3)
    cache.write_text(json.dumps(ratios, indent=1), encoding="utf-8")
    return ratios


def size_from_cap(cap_px, font, ratios, frame_w=720):
    r = ratios.get(font) or 0.6
    return round(min(max(float(cap_px) / (frame_w * r), 0.02), 0.2), 4)


def scene_cuts(video):
    """Cuts = spikes in frame-to-frame change. Catches hard cuts AND jump cuts / punch-in zooms,
    which a fixed scene threshold misses because the shot looks almost the same."""
    p = subprocess.run([ffmpeg(), "-hide_banner", "-i", str(video), "-an", "-vf",
                        "scale=320:-2,select='gte(scene,0)',metadata=print:key=lavfi.scene_score",
                        "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    times = [float(t) for t in re.findall(r"pts_time:([\d.]+)", p.stderr)]
    scores = [float(s) for s in re.findall(r"lavfi\.scene_score=([\d.]+)", p.stderr)]
    pts = list(zip(times, scores))
    cuts = []
    for k, (t, s) in enumerate(pts):
        window = [x for _, x in pts[max(0, k - 8):k] + pts[k + 1:k + 9]]
        local = float(np.median(window)) if window else 0.0
        if t > 0.1 and (s > 0.3 or (s > 0.04 and s > 5 * local + 0.02)):
            if not cuts or t - cuts[-1] > 0.25:
                cuts.append(round(t, 2))
    return cuts


def cut_pairs(video, wd, cuts, fps):
    """Before|after frames for up to 8 cuts so Claude can tell new shot vs punch-in zoom."""
    for old in wd.glob("cuts_*.jpg"):
        old.unlink()
    pick = cuts if len(cuts) <= 8 else [cuts[round(i * (len(cuts) - 1) / 7)] for i in range(8)]
    frames = []
    for k, t in enumerate(pick):
        for side, ts in (("a", t - 1.5 / fps), ("b", t + 1.5 / fps)):
            f = wd / f"_pair_{k}{side}.jpg"
            run([ffmpeg(), "-y", "-v", "error", "-ss", f"{max(ts, 0):.3f}", "-i", video, "-frames:v", "1",
                 "-vf", "scale=200:-2", f])
            frames.append(f)
    if not frames:
        return []
    out = []
    for g in range(0, len(frames), 8):  # 4 pairs per image: [before|after] x 4
        chunk = frames[g:g + 8]
        inputs = sum((["-i", str(f)] for f in chunk), [])
        n = len(chunk)
        name = wd / f"cuts_{g // 8}.jpg"
        run([ffmpeg(), "-y", "-v", "error", *inputs, "-filter_complex",
             "".join(f"[{i}:v]" for i in range(n)) + f"xstack=inputs={n}:grid=2x{n // 2}:fill=gray", name])
        out.append(name.name)
    for f in frames:
        f.unlink()
    return out


def contact_sheets(video, wd, dur):
    for old in list(wd.glob("sheet_*.jpg")) + list(wd.glob("detail_*.jpg")):
        old.unlink()
    step = max(0.5, dur / 48)  # <= ~48 frames -> 4 sheets of 4x3
    font = "C\\:/Windows/Fonts/arialbd.ttf"
    vf = (f"fps=1/{step:.3f},scale=240:-2,"
          f"drawtext=fontfile='{font}':text='%{{pts\\:hms}}':x=6:y=6:fontsize=16:fontcolor=white:box=1:boxcolor=black@0.7,"
          f"tile=4x3:padding=4:color=gray")
    run([ffmpeg(), "-y", "-v", "error", "-i", video, "-an", "-vf", vf, "-q:v", "3", wd / "sheet_%02d.jpg"])
    for k, frac in enumerate((0.08, 0.3, 0.55, 0.8)):
        run([ffmpeg(), "-y", "-v", "error", "-ss", f"{dur * frac:.2f}", "-i", video, "-frames:v", "1",
             "-vf", "scale=720:-2", "-q:v", "3", wd / f"detail_{k}.jpg"])
    return step


def audio_stats(wd, words):
    with wave.open(str(wd / "audio16k.wav"), "rb") as wf:
        sr = wf.getframerate()
        a = np.frombuffer(wf.readframes(wf.getnframes()), np.int16).astype(np.float32) / 32768.0

    def db(s, e):
        seg = a[int(s * sr):int(e * sr)]
        return float(20 * np.log10(np.sqrt(np.mean(seg ** 2)) + 1e-9)) if len(seg) else -120.0

    speech = [db(w["start"], w["end"]) for w in words if w["end"] - w["start"] > 0.1]
    gaps = [(words[i]["end"], words[i + 1]["start"]) for i in range(len(words) - 1)
            if words[i + 1]["start"] - words[i]["end"] > 0.25]
    gap_db = [db(s + 0.05, e - 0.05) for s, e in gaps]
    sp = float(np.median(speech)) if speech else -20.0
    gd = float(np.median(gap_db)) if gap_db else -90.0
    return {"speech_db": round(sp, 1), "gap_db": round(gd, 1),
            # A bed under the voice keeps the gaps well above room-tone silence.
            "music_bed_likely": bool(gap_db) and gd > -42 and gd > sp - 22}


def measure(video: Path):
    wd = workdir_for(video)
    if not (wd / "transcript.json").exists():
        run([sys.executable, Path(__file__).parent / "transcribe.py", video])
    t = json.loads((wd / "transcript.json").read_text(encoding="utf-8"))
    info, words = t["probe"], t["words"]
    dur = info["duration"]

    cuts = scene_cuts(video)
    shots = [b - a for a, b in zip([0.0] + cuts, cuts + [dur]) if b - a > 0.05]
    talk = sum(w["end"] - w["start"] for w in words)
    gaps = [words[i + 1]["start"] - words[i]["end"] for i in range(len(words) - 1)]
    step = contact_sheets(video, wd, dur)
    pairs = cut_pairs(video, wd, cuts, info.get("fps") or 30)

    analysis = {
        "duration": round(dur, 2), "width": info.get("width"), "height": info.get("height"),
        "aspect": f"{info.get('width')}x{info.get('height')}",
        "cuts": cuts, "shot_count": len(shots),
        "avg_shot_s": round(float(np.mean(shots)), 2) if shots else round(dur, 2),
        "words": len(words), "words_per_sec": round(len(words) / dur, 2) if dur else 0,
        "words_per_speaking_sec": round(len(words) / talk, 2) if talk else 0,
        "speech_starts_at": words[0]["start"] if words else None,
        "median_gap_s": round(float(np.median(gaps)), 2) if gaps else None,
        "pauses_over_0_4s": sum(g > 0.4 for g in gaps),
        **(audio_stats(wd, words) if words else {}),
        "sheet_every_s": round(step, 2),
        "sheets": sorted(p.name for p in wd.glob("sheet_*.jpg")),
        "details": sorted(p.name for p in wd.glob("detail_*.jpg")),
        "cut_pairs": pairs,
    }
    (wd / "analysis.json").write_text(json.dumps(analysis, indent=1), encoding="utf-8")
    analysis["_video"] = str(video)
    return wd, analysis


def recipe_prompt(analysis, transcript_txt, name):
    return f"""You are a senior short-form video editor. Reverse-engineer the EDIT of the example video below
so it can be recreated on someone else's raw footage. Look at every image file listed (use the Read tool
on each one; they are in the current directory): the sheet_*.jpg grids show one frame every
{analysis['sheet_every_s']}s with the timestamp in the corner, the detail_*.jpg files are larger frames
(720px wide), and each cuts_*.jpg shows detected cuts as rows of [frame just before | frame just after]:
same scene but tighter/looser framing = punch-in zoom (estimate the zoom factor from how much bigger the
subject gets); different scene = new shot / b-roll. The "cuts" list in <measured> has every detected cut time.

Measuring text size: in a detail frame (720px wide), measure the height in pixels of a CAPITAL letter
(e.g. the H or E, top to bottom, not including outline/box) and report it as "cap_px". Do this for the
captions and for each overlay separately - measure, don't guess.

Study: hook (first 1-3s: words AND on-screen text), story structure beat by beat, pacing (cut
frequency, jump cuts, punch-in zooms = same shot suddenly tighter), caption look (font feel, size,
position, case, words per caption, colours, active-word highlight, outline/box), other text overlays
(when, where, what they say, their look), framing, b-roll/product shots, and music.

<measured>
{json.dumps({k: v for k, v in analysis.items() if not k.startswith("_")}, indent=1)}
</measured>

<transcript>
{transcript_txt}
</transcript>

Return ONLY a JSON object (no prose, no code fences):
{{
  "name": "{name or 'short name for this style'}",
  "summary": ["6-10 short lines describing what this edit does, for the creator"],
  "length_s": number,
  "structure": [{{"beat": "hook|problem|product|demo|proof|offer|cta|other", "from": s, "to": s,
                  "what": "what happens / is said", "on_screen_text": "text or empty"}}],
  "pacing": {{"max_gap": 0.15-0.6, "avg_shot_s": number, "speed": 1.0-1.25 (only >1 if speech sounds sped up / is very fast),
             "punch_in": {{"enabled": bool, "amount": 1.05-1.3, "pattern": "alternate|every|none"}}}},
  "captions": {{"enabled": bool, "font": one of {json.dumps(FONTS)}, "cap_px": capital letter height in a detail frame,
               "pos": 0-1 vertical centre of captions (0=top), "uppercase": bool, "words": 1-5,
               "color": "#RRGGBB", "highlight": "#RRGGBB", "highlight_mode": "color|pill|none",
               "outline": 0-12 (px at 1080 wide), "outline_color": "#RRGGBB", "shadow": 0-6,
               "box": bool, "box_color": "#RRGGBB"}},
  (captions: a coloured shape behind EVERY caption = box:true + box_color; behind only the word being
   spoken = highlight_mode "pill" + highlight; active word in a different text colour = "color".
   With 1-word captions every word is the active word, so a shape behind it = box:true.)
  "overlays": [{{"role": "hook|label|cta|other", "from": s, "to": s, "text": "exact text", "pos": "top|center|bottom",
                "style": "box|outline", "font": one of the fonts, "cap_px": capital letter height in a detail frame,
                "color": "#RRGGBB", "bg": "#RRGGBB"}}],
  "image_overlays": [{{"from": s, "to": s, "what": "e.g. TikTok logo / screenshot of AliExpress product page",
                      "kind": "logo|app_screenshot|product_photo|proof_of_results|sticker|other",
                      "keyword": "the spoken word or phrase it illustrates, e.g. tiktok",
                      "approx_box": [x0, y0, x1, y1] as fractions of the frame (0-1)}}],
  (image_overlays = only pictures ADDED ON TOP of the footage - pop-up logos, screenshot cards, stickers,
   emoji - not the filmed scene itself. kind "proof_of_results" = someone's earnings,
   sales, payouts, dashboards, follower counts or customer testimonials.
   IMPORTANT: any DESIGNED graphic is an image_overlay even if it contains words - e.g. colour swatch
   cards, labelled badges, price tags, rounded cards with a name and code. Do NOT turn those into text
   "overlays"; "overlays" is only for plain typed text (a title, a caption-like line, a CTA word).
   When pictures appear one after another (a stack of cards building up, a series of pop-ups), list
   EACH one as its own image_overlay with its OWN tight box, the moment it appears ("from") and the
   moment it disappears ("to") - not one item for the whole group.)
  "framing": {{"aspect": "9:16|4:5|1:1|16:9", "fit": "crop|blur"}},
  "music": {{"has_music": bool, "vibe": "e.g. upbeat trending pop, lo-fi, none"}},
  "cannot_copy": ["things that need footage the creator must film themselves, e.g. product close-up b-roll"]
}}"""


def extract_images(video: Path, wd: Path, recipe, log=None):
    """Cut the pictures the example lays over its footage (logos, screenshot cards) out of full-res
    frames, so they can be reused on the creator's video. Two Claude passes: precise boxes on a
    gridded frame, then a check of every crop. Other people's results/earnings are never taken."""
    cands = [c for c in (recipe.get("image_overlays") or []) if isinstance(c, dict)
             and c.get("kind") != "proof_of_results"][:20]
    adir = wd / "assets"
    if adir.exists():
        shutil.rmtree(adir)
    adir.mkdir()
    if not cands:
        return []
    for k, c in enumerate(cands):
        t = (float(c.get("from", 0)) + float(c.get("to", c.get("from", 0)))) / 2
        run([ffmpeg(), "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", video, "-frames:v", "1", adir / f"frame_{k}.png"])
        run([ffmpeg(), "-y", "-v", "error", "-i", adir / f"frame_{k}.png", "-vf",
             "scale=720:-2,drawgrid=w=iw/10:h=ih/10:t=1:c=yellow@0.8", adir / f"grid_{k}.jpg"])
    listing = "\n".join(f"- assets/grid_{k}.jpg: {c.get('what')} (rough box {c.get('approx_box')})"
                        for k, c in enumerate(cands))
    boxes = ask_json(f"""Each image below is a video frame with a yellow grid every 10% of width/height.
Use the Read tool on each file. For each, give the TIGHT bounding box of the described picture that is
overlaid on top of the footage (the logo/screenshot card itself - not the background, not captions).
{listing}
Return ONLY JSON: {{"boxes": [{{"k": 0, "box": [x0, y0, x1, y1]}} ...]}} with fractions 0-1 of the full frame;
use "box": null if the picture isn't visible in that frame.""", cwd=wd, tools="Read", log=log, model="sonnet")

    kept = []
    for b in boxes.get("boxes") or []:
        k, box = b.get("k"), b.get("box")
        if not isinstance(k, int) or not 0 <= k < len(cands) or not box or len(box) != 4:
            continue
        x0, y0, x1, y1 = (min(max(float(v), 0.0), 1.0) for v in box)
        if x1 - x0 < 0.04 or y1 - y0 < 0.03:
            continue
        crop = f"crop=iw*{x1 - x0:.4f}:ih*{y1 - y0:.4f}:iw*{x0:.4f}:ih*{y0:.4f}"
        run([ffmpeg(), "-y", "-v", "error", "-i", adir / f"frame_{k}.png", "-vf", crop, adir / f"img_{k}.png"])
        kept.append((k, (x0, y0, x1, y1)))
    if not kept:
        return []

    listing = "\n".join(f"- assets/img_{k}.png: should be {cands[k].get('what')}" for k, _ in kept)
    verdict = ask_json(f"""Check each cropped picture (use the Read tool on each). Keep it if it cleanly shows the
described picture - not badly cut off and not mostly background. Text that is part of the picture itself
(a clip's own subtitles, words in a screenshot) is fine; only reject it if the main video's captions run across it.
{listing}
Return ONLY JSON: {{"keep": [k, ...], "what": {{"k": "short accurate description"}}}}""", cwd=wd, tools="Read", log=log,
                       model="sonnet")
    ok = {int(k) for k in verdict.get("keep") or [] if str(k).isdigit()}
    desc = {str(k): v for k, v in (verdict.get("what") or {}).items()}
    assets = []
    for k, (x0, y0, x1, y1) in kept:
        if k not in ok:
            continue
        c = cands[k]
        a = {"id": f"img_{k}", "file": str(adir / f"img_{k}.png"), "what": desc.get(str(k), c.get("what")),
             "kind": c.get("kind"), "keyword": c.get("keyword", ""), "from": c.get("from"), "to": c.get("to"),
             "box": [round(v, 4) for v in (x0, y0, x1, y1)], "width": round(x1 - x0, 3)}
        # If the pop-up moves (a clip, not a still), cut that clip out of the example too.
        t0, t1 = float(c.get("from", 0) or 0), float(c.get("to", 0) or 0)
        if t1 - t0 >= 0.6 and _moves(video, (x0, y0, x1, y1), t0, t1):
            clip = adir / f"clip_{k}.mp4"
            run([ffmpeg(), "-y", "-v", "error", "-ss", f"{t0 + 0.05:.2f}", "-to", f"{t1 - 0.05:.2f}", "-i", video, "-an",
                 "-vf", f"crop=iw*{x1 - x0:.4f}:ih*{y1 - y0:.4f}:iw*{x0:.4f}:ih*{y0:.4f},scale=trunc(iw/2)*2:trunc(ih/2)*2",
                 "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p", clip])
            a["video"] = str(clip)
        assets.append(a)
    return assets


def _moves(video, box, t0, t1):
    """Does the content inside the box change over time (a playing clip) or is it a still card?"""
    x0, y0, x1, y1 = box
    p = subprocess.run([ffmpeg(), "-v", "error", "-ss", f"{t0:.2f}", "-to", f"{t1:.2f}", "-i", str(video), "-an", "-vf",
                        f"crop=iw*{x1 - x0:.4f}:ih*{y1 - y0:.4f}:iw*{x0:.4f}:ih*{y0:.4f},scale=64:64,fps=5,format=gray",
                        "-f", "rawvideo", "-"], capture_output=True, creationflags=NO_WINDOW)
    frames = np.frombuffer(p.stdout, np.uint8)
    n = len(frames) // (64 * 64)
    if n < 3:
        return False
    f = frames[:n * 64 * 64].reshape(n, 64 * 64).astype(np.float32)
    return float(np.mean(np.abs(np.diff(f, axis=0)))) > 4.0


def make_recipe(wd: Path, analysis, name="", log=None):
    prompt = recipe_prompt(analysis, (wd / "transcript.txt").read_text(encoding="utf-8"), name)
    recipe = ask_json(prompt, cwd=wd, tools="Read", log=log)
    ratios = font_cap_ratios()
    for block in [recipe.get("captions") or {}] + list(recipe.get("overlays") or []):
        if block.get("cap_px"):  # detail frames are 720px wide, so cap_px/720 = fraction of video width
            block["size"] = size_from_cap(block["cap_px"], block.get("font", "Arial Black"), ratios)
    try:
        recipe["image_assets"] = extract_images(Path(analysis["_video"]), wd, recipe, log)
    except Exception as e:  # pictures are a bonus; never fail the whole analysis over them
        recipe["image_assets"] = []
        if log:
            log.write(f"image extraction failed: {e!r}\n")
    if name:
        recipe["name"] = name
    recipe["analysis"] = {k: analysis[k] for k in ("duration", "avg_shot_s", "shot_count", "words_per_sec",
                                                   "words_per_speaking_sec", "music_bed_likely") if k in analysis}
    (wd / "recipe.json").write_text(json.dumps(recipe, indent=1, ensure_ascii=False), encoding="utf-8")
    return recipe


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--name", default="")
    ap.add_argument("--measure-only", action="store_true")
    args = ap.parse_args()
    wd, analysis = measure(Path(args.video).resolve())
    print(json.dumps(analysis, indent=1))
    if not args.measure_only:
        r = make_recipe(wd, analysis, args.name)
        print("\n".join(r.get("summary", [])))
        print(f"-> {wd / 'recipe.json'}")


if __name__ == "__main__":
    main()
