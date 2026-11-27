"""Render an EDL to a finished UGC video: cuts with smooth transitions, reframe, punch-ins, styled
captions, text + picture overlays, music, loudness.

    python tools/render.py work/clip
    python tools/render.py work/clip --hook "I tried this for 30 days" --music assets/music/beat.mp3
    python tools/render.py work/clip --aspect 1:1 --fit blur --no-captions --out out/clip_square.mp4
    python tools/render.py work/clip --style work/clip/style.json   # look copied from an example video

--style JSON (all keys optional; anything given overrides the matching flag):
  {"speed": 1.05, "punch_in": {"enabled": true, "amount": 1.15, "pattern": "alternate"},
   "framing": {"aspect": "9:16", "fit": "crop"},
   "captions": {"enabled": true, "font": "Poppins Black", "size": 0.08, "pos": 0.7, "uppercase": true,
                "words": 2, "color": "#FFFFFF", "highlight": "#FFE14D", "highlight_mode": "color|pill|none",
                "outline": 6, "outline_color": "#000000", "shadow": 2, "box": false, "box_color": "#000000"},
   "overlays": [{"text": "...", "from_word": 0, "to_word": 9}  or  {"text": "...", "from": 0, "to": 2.5},
                 + "pos": "top|center|bottom", "style": "box|outline", "font", "size", "color", "bg"],
   "images": [{"path": "C:/.../logo.png", "from_word": 12, "to_word": 15  (or "from"/"to"),
               "pos": "top|center", "width": 0.45}]}

Transitions: every cut gets a ~40 ms audio crossfade (no dip, no click), a 2-frame picture blend,
and alternating subtle punch-in zoom - the standard way short-form editors hide jump cuts.
"""
import argparse
import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from common import ROOT, ffmpeg, ffprobe, probe, render_ffmpeg, run  # noqa: E402

SIZES = {"9:16": (1080, 1920), "4:5": (1080, 1350), "1:1": (1080, 1080), "16:9": (1920, 1080)}
FONTS_DIR = ROOT / "assets" / "fonts"
AUDIO_XF = 0.04         # audio crossfade at each cut (s)
VIDEO_XF_FRAMES = 2     # picture blend at each cut (frames)
MIN_CAPTION = 0.065     # captions never smaller than this (fraction of width) - readable on a phone
MIN_OVERLAY = 0.045
DEFAULT_PUNCH = {"enabled": True, "amount": 1.07, "pattern": "alternate"}


def ass_time(t):
    t = max(t, 0)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def ass_escape(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", "\\N")


def ass_color(c, default="&H00FFFFFF&"):
    """'#RRGGBB' or '&HBBGGRR&' -> '&H00BBGGRR&'."""
    if not c:
        return default
    c = str(c).strip()
    if c.startswith("&H"):
        return c if c.endswith("&") else c + "&"
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", c)
    if not m:
        return default
    rr, gg, bb = m.group(1)[0:2], m.group(1)[2:4], m.group(1)[4:6]
    return f"&H00{bb}{gg}{rr}&".upper()


def image_size(path):
    out = subprocess.run([ffprobe(), "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height", "-of", "json", str(path)], capture_output=True, text=True).stdout
    s = json.loads(out)["streams"][0]
    return int(s["width"]), int(s["height"])


def timeline_words(words, segs, speed):
    """Kept words with their times on the output timeline, plus index -> (start, end) lookup."""
    by_i = {w["i"]: w for w in words}
    out, where, offset = [], {}, 0.0
    for sg in segs:
        for i in sg["words"]:
            w = by_i[i]
            s = (min(max(w["start"], sg["start"]), sg["end"]) - sg["start"] + offset) / speed
            e = (min(max(w["end"], sg["start"]), sg["end"]) - sg["start"] + offset) / speed
            where.setdefault(i, (s, e))
            text = re.sub(r"[.,;:]+$", "", w["w"]).strip()
            if text:
                out.append({"t": text, "s": s, "e": e, "brk": w["w"][-1:] in ".?!,"})
        offset += sg["end"] - sg["start"]
    return out, where, offset / speed


def window(item, where, total):
    """Output-timeline (start, end) for an overlay/image anchored to words or to seconds."""
    if "from_word" in item and int(item["from_word"]) in where:
        s = where[int(item["from_word"])][0]
        e = where.get(int(item.get("to_word", item["from_word"])), (s, s + 2.5))[1] + 0.3
    else:
        s, e = float(item.get("from", 0)), float(item.get("to", 3))
    s = max(0.0, s)
    return s, min(max(e, s + 1.0), total)


def layout(texts, images, W, H, cap):
    """Place text overlays and pictures so nothing that's on screen at the same time collides:
    items in the same zone stack, and the bottom zone sits above the captions."""
    cap_top = H * 0.9
    if cap.get("enabled", True):
        cy, cs = H * float(cap.get("pos", 0.7)), W * float(cap["size"])
        cap_top = cy - cs * 0.9
    placed = []  # (zone, s, e, y0, y1)

    def text_h(t):
        size = W * float(t.get("size", 0.06))
        per_line = max(8, int((W - 160) / (size * 0.55)))
        lines = math.ceil(len(str(t.get("text", ""))) / per_line)
        return lines * size * 1.25 + (36 if t.get("style", "box") == "box" else 8)

    items = [("text", t, text_h(t)) for t in texts] + [("img", im, im["_h"] + 16) for im in images]
    items.sort(key=lambda x: (x[1]["_s"], 0 if x[0] == "text" else 1))
    for kind, it, h in items:
        zone = it.get("pos", "top")
        zone = {"upper": "top", "lower": "bottom"}.get(zone, zone)
        if zone not in ("top", "center", "bottom", "side"):
            zone = "top"
        if zone == "side":  # small badges (logos): upper right, clear of a centred face and centred titles
            busy = [p for p in placed if p[0] == "side" and p[1] < it["_e"] and it["_s"] < p[2]]
            it["_y"] = int(max([H * 0.27] + [p[4] + 18 for p in busy]))
            it["_x"] = int(W - it.get("_w", 0) - W * 0.05)
            placed.append(("side", it["_s"], it["_e"], it["_y"], it["_y"] + h))
            continue
        if zone == "bottom" and cap.get("enabled", True) and cap_top < H * 0.62:
            zone = "top"  # captions own the lower half; don't pile on top of them
        busy = [p for p in placed if p[0] == zone and p[1] < it["_e"] and it["_s"] < p[2]]
        if zone == "top":
            y0 = max([H * 0.11] + [p[4] + 18 for p in busy])
        elif zone == "center":
            y0 = max([H * 0.36] + [p[4] + 18 for p in busy])
        else:
            y1 = min([min(cap_top - 24, H * 0.88)] + [p[3] - 18 for p in busy])
            y0 = y1 - h
        it["_y"] = int(y0)
        placed.append((zone, it["_s"], it["_e"], y0, y0 + h))


def build_ass(timeline, W, H, cap, texts):
    styles, events = [], []
    s_ = W / 1080  # style numbers are given for a 1080-wide frame

    if cap.get("enabled", True):
        size = int(W * float(cap["size"]))
        y = int(H * float(cap.get("pos", 0.70)))
        outline = float(cap.get("outline", 6) or 0)
        # A coloured box/pill behind captions is drawn as a very thick outline in that colour: it gets
        # rounded corners like CapCut/TikTok captions. Analyses describe the same look either as
        # box+box_color or as a thick outline with box_color, so both map here.
        oc = cap.get("outline_color")
        if cap.get("box") or (not oc and cap.get("box_color") and outline >= 10):
            oc, outline = cap.get("box_color") or "#000000", max(outline, 16)
        outline = max(outline, 3)  # always enough edge to read on any background
        styles.append(
            f"Style: Cap,{cap.get('font', 'Arial Black')},{size},{ass_color(cap.get('color'))},&H00FFFFFF,"
            f"{ass_color(oc or '#000000')},&H80000000,1,0,0,0,100,100,0,0,1,{outline * s_:.1f},"
            f"{float(cap.get('shadow', 2)) * s_:.1f},5,60,60,0,1")
        hi, mode = ass_color(cap.get("highlight"), "&H0000E5FF&"), cap.get("highlight_mode", "color")
        base, upper, nwords = ass_color(cap.get("color")), cap.get("uppercase", True), int(cap.get("words", 3))
        outline_px = outline * s_

        chunks, cur = [], []
        for w in timeline:
            if cur and (len(cur) >= nwords or w["s"] - cur[-1]["e"] > 0.3):
                chunks.append(cur)
                cur = []
            cur.append(w)
            if w["brk"]:
                chunks.append(cur)
                cur = []
        if cur:
            chunks.append(cur)

        for ci, ch in enumerate(chunks):
            nxt = chunks[ci + 1][0]["s"] if ci + 1 < len(chunks) else ch[-1]["e"] + 0.5
            chunk_end = min(ch[-1]["e"] + 0.25, nxt)
            for wi, w in enumerate(ch):
                s = ch[0]["s"] if wi == 0 else w["s"]
                e = ch[wi + 1]["s"] if wi + 1 < len(ch) else chunk_end
                if e <= s:
                    continue
                parts = []
                for k, x in enumerate(ch):
                    t = ass_escape(x["t"].upper() if upper else x["t"])
                    if k != wi or mode == "none":
                        parts.append(t)
                    elif mode == "pill":  # thick outline in the highlight colour reads as a box behind the word
                        parts.append(f"{{\\3c{hi}\\bord{max(outline_px, 10 * s_) + 8 * s_:.0f}}}{t}"
                                     f"{{\\3c{ass_color(oc or '#000000')}\\bord{outline_px:.0f}}}")
                    else:
                        parts.append(f"{{\\c{hi}\\fscx108\\fscy108}}{t}{{\\c{base}\\fscx100\\fscy100}}")
                events.append(f"Dialogue: 0,{ass_time(s)},{ass_time(e)},Cap,,0,0,0,,"
                              f"{{\\an5\\pos({W // 2},{y})}}{' '.join(parts)}")

    for k, ov in enumerate(texts):
        size = int(W * float(ov["size"]))
        boxed = ov.get("style", "box") == "box"
        fg = ass_color(ov.get("color"), "&H00000000&" if boxed else "&H00FFFFFF&")
        bg = ass_color(ov.get("bg"), "&H00FFFFFF&" if boxed else "&H00000000&")
        styles.append(f"Style: O{k},{ov.get('font', 'Arial Black')},{size},{fg},{fg},{bg},{bg},1,0,0,0,100,100,0,0,"
                      f"{3 if boxed else 1},{(14 if boxed else 5) * s_:.0f},0,8,80,80,0,1")
        y = ov["_y"] + (14 * s_ if boxed else 0)
        fade = "{\\fad(120,120)}"
        events.append(f"Dialogue: 1,{ass_time(ov['_s'])},{ass_time(ov['_e'])},O{k},,0,0,0,,"
                      f"{{\\an8\\pos({W // 2},{int(y)})}}{fade}{ass_escape(str(ov.get('text', '')))}")

    hdr = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{chr(10).join(styles)}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    return hdr + "\n".join(events) + "\n", bool(events)


def gpu_encode(wd, inputs, script, venc, W, H, fps, total, out, gpu_ff):
    """Filters run in the main ffmpeg (9.x); raw frames are piped to the GPU-capable ffmpeg (7.1, whose
    NVENC works with this laptop's driver - but whose filters mis-handle this graph) for encoding.
    Audio goes to a side file and is muxed in at the end (stream copy, ~instant)."""
    vtmp, atmp = wd / "_video_gpu.mp4", wd / "_audio.m4a"
    p1 = subprocess.Popen([ffmpeg(), "-y", "-v", "error", *inputs, "-/filter_complex", script,
                           "-map", "[vout]", "-t", f"{total:.3f}", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-",
                           "-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-t", f"{total:.3f}", str(atmp)],
                          cwd=wd, stdout=subprocess.PIPE)
    p2 = subprocess.Popen([gpu_ff, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p",
                           "-s", f"{W}x{H}", "-r", str(fps), "-i", "-", *venc, str(vtmp)], stdin=p1.stdout)
    p1.stdout.close()  # so p1 gets SIGPIPE-equivalent if the encoder dies
    if p2.wait() or p1.wait():
        raise RuntimeError(f"render failed (filters exit {p1.returncode}, gpu encoder exit {p2.returncode})")
    run([ffmpeg(), "-y", "-v", "error", "-i", vtmp, "-i", atmp, "-map", "0:v", "-map", "1:a", "-c", "copy",
         "-movflags", "+faststart", str(out)])
    vtmp.unlink(missing_ok=True)
    atmp.unlink(missing_ok=True)


def zoom_for(i, punch):
    if not punch or not punch.get("enabled"):
        return 1.0
    amt = min(max(float(punch.get("amount", 1.15)), 1.0), 1.5)
    pattern = punch.get("pattern", "alternate")
    if pattern == "every":
        return 1.0 + (amt - 1.0) * (1 + i % 2)  # step in on every cut: 1x/2x of the amount
    if pattern == "alternate":
        return amt if i % 2 else 1.0
    return 1.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("workdir")
    ap.add_argument("--out", default=None)
    ap.add_argument("--aspect", default="9:16", choices=[*SIZES, "source"])
    ap.add_argument("--fit", default="crop", choices=["crop", "blur"],
                    help="crop = fill frame (center crop); blur = whole shot over blurred background")
    ap.add_argument("--no-captions", action="store_true")
    ap.add_argument("--caption-words", type=int, default=3)
    ap.add_argument("--caption-pos", type=float, default=0.70, help="0=top .. 1=bottom")
    ap.add_argument("--caption-size", type=float, default=0.085, help="font size as fraction of width")
    ap.add_argument("--font", default="Arial Black")
    ap.add_argument("--highlight", default="&H0000E5FF&", help="active-word colour, #RRGGBB or ASS &HBBGGRR&")
    ap.add_argument("--no-uppercase", dest="uppercase", action="store_false")
    ap.add_argument("--hook", default=None, help="on-screen hook text for the opening seconds")
    ap.add_argument("--hook-secs", type=float, default=3.0)
    ap.add_argument("--style", default=None, help="JSON style file (see module docstring)")
    ap.add_argument("--hard-cuts", action="store_true", help="no crossfades / blends / auto punch-in")
    ap.add_argument("--music", default=None)
    ap.add_argument("--music-vol", type=float, default=0.12)
    ap.add_argument("--lufs", type=float, default=-14.0)
    ap.add_argument("--cpu", action="store_true", help="force libx264 even if NVENC works")
    ap.add_argument("--ffmpeg", default=None, help="use this ffmpeg binary for the render (testing)")
    ap.add_argument("--no-checks", action="store_true", help="skip writing check frames")
    ap.add_argument("--bench-null", action="store_true", help="run the filters but don't encode (timing)")
    ap.add_argument("--audio-only", action="store_true", help="render just the edited audio (for the cut check)")
    args = ap.parse_args()

    wd = Path(args.workdir).resolve()
    edl = json.loads((wd / "edl.json").read_text(encoding="utf-8"))
    tr = json.loads((wd / "transcript.json").read_text(encoding="utf-8"))
    style = json.loads(Path(args.style).read_text(encoding="utf-8-sig")) if args.style else {}
    src = Path(edl["source"])
    info = probe(src)
    segs = [s for s in edl["segments"] if s["end"] - s["start"] > 0.12]
    if not segs:
        raise SystemExit("EDL has no segments.")

    framing = style.get("framing") or {}
    aspect = framing.get("aspect") if framing.get("aspect") in SIZES else args.aspect
    fit = framing.get("fit") if framing.get("fit") in ("crop", "blur") else args.fit
    speed = min(max(float(style.get("speed", 1.0) or 1.0), 0.8), 1.3)
    smooth = not args.hard_cuts and len(segs) > 1
    punch = style.get("punch_in")
    if smooth and not (punch and punch.get("enabled")):
        punch = DEFAULT_PUNCH  # a subtle alternate zoom is what makes jump cuts read as intentional
    cap = {"enabled": not args.no_captions, "font": args.font, "size": args.caption_size, "pos": args.caption_pos,
           "uppercase": args.uppercase, "words": args.caption_words, "highlight": args.highlight}
    cap.update(style.get("captions") or {})
    cap["size"] = max(float(cap.get("size") or MIN_CAPTION), MIN_CAPTION)
    if args.no_captions:
        cap["enabled"] = False
    texts = [dict(o) for o in (style.get("overlays") or []) if str(o.get("text", "")).strip()]
    if args.hook:
        texts.insert(0, {"text": args.hook, "from": 0, "to": args.hook_secs, "pos": "top", "style": "box"})
    for t in texts:
        t["size"] = max(float(t.get("size") or 0.06), MIN_OVERLAY)
        # Short titles stay on one line (like the example) - shrink up to 40% rather than wrap.
        n = len(str(t.get("text", "")))
        if 0 < n <= 40 and n * t["size"] * 0.58 > 0.9:
            t["size"] = max(0.9 / (n * 0.58), t["size"] * 0.6)

    if aspect == "source":
        W, H = info["width"] - info["width"] % 2, info["height"] - info["height"] % 2
    else:
        W, H = SIZES[aspect]
    fps = info.get("fps") or 30
    tonemap = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
               "zscale=t=bt709:m=bt709:r=tv,format=yuv420p," if info.get("hdr") else "")

    # Lip sync: every segment is a whole number of frames, and its audio is cut to exactly that length.
    # Otherwise each cut drifts by up to a frame (phone footage has irregular frame timing) and over
    # 20-30 cuts the mouth ends up half a second off the voice.
    for sg in segs:
        sg["_frames"] = max(1, round((sg["end"] - sg["start"]) * fps))
        sg["end"] = round(sg["start"] + sg["_frames"] / fps, 6)
    timeline, where, total = timeline_words(tr["words"], segs, speed)
    for t in texts:
        t["_s"], t["_e"] = window(t, where, total)
    images = []
    # Text with emoji -> colour PNG card (libass draws emoji as black outlines); it's laid out like a picture.
    import textcard
    for k, t in enumerate([t for t in texts if textcard.has_emoji(t.get("text"))]):
        p, cw, ch = textcard.render(t, W, wd / f"textcard_{k}.png")
        images.append({"_path": p, "_w": cw // 2 * 2, "_h": ch // 2 * 2, "_s": t["_s"], "_e": t["_e"],
                       "pos": t.get("pos", "top"), "badge": True, "what": f"title: {t['text'][:30]}"})
    texts = [t for t in texts if not textcard.has_emoji(t.get("text"))]
    for im in style.get("images") or []:
        p = Path(im.get("path", ""))
        if not p.is_file():
            continue
        iw, ih = image_size(p)
        w = int(W * min(max(float(im.get("width", 0.5)), 0.08), 0.85)) // 2 * 2
        h = int(w * ih / iw) // 2 * 2
        if h > H * 0.4:  # very tall screenshots: cap the height instead
            h = int(H * 0.4) // 2 * 2
            w = int(h * iw / ih) // 2 * 2
        s, e = window(im, where, total)
        item = {**im, "_path": p, "_w": w, "_h": h, "_s": s, "_e": e}
        if im.get("video") and Path(im["video"]).is_file():
            item["_video"] = Path(im["video"])
        if im.get("pos") == "abs":  # same spot as in the example video
            item["_x"] = int(min(max(float(im.get("x", 0)), 0), 1) * W) // 2 * 2
            item["_y"] = int(min(max(float(im.get("y", 0)), 0), 1) * H) // 2 * 2
        images.append(item)
    layout(texts, [i for i in images if i.get("pos") != "abs"], W, H, cap)

    # Zoom changes only where the viewer expects a cut: a new sentence (long pause before it) or a real
    # jump in the script (a retake/ramble was removed, or a reordered line). Tiny pause removals inside
    # a sentence keep the same framing so they don't look like a break mid-sentence.
    by_i = {w["i"]: w for w in tr["words"]}
    zoom_step, zooms = 0, []
    for i, sg in enumerate(segs):
        if i:
            prev = segs[i - 1]
            a, b = prev["words"][-1], sg["words"][0]
            gap = by_i[b]["start"] - by_i[a]["end"]
            new_beat = b != a + 1 or gap >= 0.45 or by_i[a]["w"][-1:] in ".?!"
            zoom_step += 1 if new_beat else 0
        zooms.append(zoom_for(zoom_step, punch))

    # ---------- per-segment video/audio ----------
    D = VIDEO_XF_FRAMES / fps if smooth else 0.0
    XA = AUDIO_XF if smooth else 0.0
    f, fa = [], []  # video graph / audio graph (audio alone is enough for the cut-off-word check)
    for i, sg in enumerate(segs):
        last = i == len(segs) - 1
        v_end = sg["end"]  # video segments are exact; the cut softening happens after the concat
        a_end = min(sg["end"] + (0 if last else XA), info["duration"])
        z = zooms[i]
        zw, zh = int(W * z) // 2 * 2, int(H * z) // 2 * 2
        if fit == "crop":
            frame = f"scale={zw}:{zh}:force_original_aspect_ratio=increase:flags=bilinear,crop={W}:{H},setsar=1"
            exact = f"tpad=stop_mode=clone:stop=3,trim=end_frame={sg['_frames']},setpts=PTS-STARTPTS"
            f.append(f"[0:v]trim=start={sg['start']}:end={v_end + 0.1:.3f},setpts=PTS-STARTPTS,{tonemap}{frame},"
                     f"fps={fps},{exact},format=yuv420p,settb=AVTB[v{i}];")
        else:
            f.append(f"[0:v]trim=start={sg['start']}:end={v_end:.3f},setpts=PTS-STARTPTS,{tonemap}split[b{i}][f{i}];"
                     f"[b{i}]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=30:2,"
                     f"eq=brightness=-0.08[bb{i}];[f{i}]scale={zw}:{zh}:force_original_aspect_ratio=decrease,"
                     f"crop='min(iw,{W})':'min(ih,{H})'[ff{i}];[bb{i}][ff{i}]overlay=(W-w)/2:(H-h)/2,setsar=1,"
                     f"fps={fps},tpad=stop_mode=clone:stop=3,trim=end_frame={sg['_frames']},setpts=PTS-STARTPTS,"
                     f"format=yuv420p,settb=AVTB[v{i}];")
        fade = "" if smooth else f",afade=t=in:d=0.015,afade=t=out:st={max(sg['end'] - sg['start'] - 0.015, 0):.3f}:d=0.015"
        # apad+atrim: exactly the segment's frame-aligned length (+XA for the crossfade), never shorter
        fa_len = sg["_frames"] / fps + (0 if last else XA)
        # aresample async: phone audio has small timestamp gaps (dropped samples); fill them so the
        # sound stays where the camera put it relative to the picture - otherwise lips drift.
        fa.append(f"[0:a]atrim=start={sg['start']}:end={a_end + 0.1:.3f},asetpts=PTS-STARTPTS,"
                  f"aresample=48000:async=1:first_pts=0,"
                  f"aformat=sample_rates=48000:channel_layouts=stereo,apad=pad_dur=0.2,"
                  f"atrim=duration={fa_len:.6f},asetpts=PTS-STARTPTS{fade}[a{i}];")

    if len(segs) == 1:
        f.append("[v0]null[vc];")
        fa.append("[a0]anull[acat];")
    elif smooth:
        # Video: clean hard jump cuts (one concat) - the alternating punch-in is what makes them look
        # intentional. No frame blending: tmix switched on/off per cut emitted blank (green) frames, and
        # a chain of 30+ xfades was quadratic and most of the render time.
        f.append("".join(f"[v{i}]" for i in range(len(segs))) + f"concat=n={len(segs)}:v=1:a=0[vc];")
        # Audio: each segment carries XA extra at its end, which the crossfade eats exactly,
        # so sound stays in sync with the picture.
        prev = "a0"
        for i in range(1, len(segs)):
            out = "acat" if i == len(segs) - 1 else f"ax{i}"
            fa.append(f"[{prev}][a{i}]acrossfade=d={XA}:c1=tri:c2=tri[{out}];")
            prev = out
    else:
        f.append("".join(f"[v{i}]" for i in range(len(segs))) + f"concat=n={len(segs)}:v=1:a=0[vc];")
        fa.append("".join(f"[a{i}]" for i in range(len(segs))) + f"concat=n={len(segs)}:v=0:a=1[acat];")

    vlast = "vc"
    if abs(speed - 1.0) > 0.01:
        f.append(f"[vc]setpts=PTS/{speed:.3f}[vsp];")
        fa.append(f"[acat]atempo={speed:.3f}[ac];")
        vlast = "vsp"
    else:
        fa.append("[acat]anull[ac];")

    # ---------- pictures (fade in/out, white card border) ----------
    inputs = ["-i", str(src)]
    # Each picture is resized ONCE up front and only exists as a stream while it's on screen
    # (its input is just e-s long, shifted to start at s) - not re-scaled on every frame of the video.
    from PIL import Image, ImageOps
    for k, im in enumerate(images):
        s, e = im["_s"], im["_e"]
        dur = max(e - s, 0.3)
        fd = 0.12 if im.get("_video") else 0.18
        if im.get("_video"):  # moving pop-up (a clip cut out of the example), looped for its window
            inputs += ["-stream_loop", "-1", "-t", f"{dur:.2f}", "-i", str(im["_video"])]
            prep = f"scale={im['_w']}:{im['_h']},fps={fps},"
        else:
            pic = Image.open(im["_path"]).convert("RGBA").resize((im["_w"], im["_h"]), Image.LANCZOS)
            if not im.get("badge"):  # plain screenshots get a white card border
                pic = ImageOps.expand(pic, border=8, fill=(255, 255, 255, 255))
            pre = wd / f"_ov_{k}.png"
            pic.save(pre)
            inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{dur:.2f}", "-i", str(pre)]
            prep = ""
        f.append(f"[{k + 1}:v]{prep}format=rgba,fade=t=in:st=0:d={fd}:alpha=1,"
                 f"fade=t=out:st={max(dur - fd, 0):.2f}:d={fd}:alpha=1,setpts=PTS-STARTPTS+{s:.3f}/TB[img{k}];"
                 f"[{vlast}][img{k}]overlay=x={im.get('_x', '(W-w)/2')}:y={im['_y']}:eof_action=pass[vi{k}];")
        vlast = f"vi{k}"

    ass, has_events = build_ass(timeline, W, H, cap, texts)
    if has_events:
        (wd / "captions.ass").write_text(ass, encoding="utf-8")
        fonts = wd / "fonts"  # relative fontsdir avoids Windows drive-letter escaping in the filter
        if FONTS_DIR.is_dir() and not fonts.exists():
            shutil.copytree(FONTS_DIR, fonts)
        f.append(f"[{vlast}]subtitles=captions.ass:fontsdir=fonts[vs];")
        vlast = "vs"
    f.append(f"[{vlast}]fps={fps},format=yuv420p[vout];")

    music = args.music or style.get("music")
    music = str(Path(music).resolve()) if music and Path(music).is_file() else None

    def audio_tail(mi):
        if music:
            return [f"[ac]asplit[voice][key];[{mi}:a]volume={style.get('music_vol', args.music_vol)}[mus];"
                    f"[mus][key]sidechaincompress=threshold=0.03:ratio=6:attack=20:release=400[duck];"
                    f"[voice][duck]amix=inputs=2:duration=first:normalize=0[mix];"
                    f"[mix]loudnorm=I={args.lufs}:TP=-1.5:LRA=11,aresample=48000[aout]"]
        return [f"[ac]loudnorm=I={args.lufs}:TP=-1.5:LRA=11,aresample=48000[aout]"]

    if args.audio_only:  # seconds instead of a minute: used to check the cuts before the real render
        out = Path(args.out).resolve() if args.out else wd / "_audio_check.m4a"
        script = wd / "filter_audio.txt"
        script.write_text("\n".join(fa + audio_tail(1)), encoding="utf-8")
        run([ffmpeg(), "-y", "-v", "error", "-i", str(src), *(["-stream_loop", "-1", "-i", music] if music else []),
             "-/filter_complex", script.name, "-map", "[aout]", "-c:a", "aac", "-b:a", "160k",
             "-t", f"{total:.3f}", str(out)], cwd=wd)
        print(f"Done (audio only): {out}")
        return

    if music:
        inputs += ["-stream_loop", "-1", "-i", music]
    f = f + fa + audio_tail(len(images) + 1)

    script = wd / "filter.txt"
    script.write_text("\n".join(f), encoding="utf-8")

    rff, nvenc = render_ffmpeg()
    if args.ffmpeg:
        rff, nvenc = args.ffmpeg, False
    if nvenc and not args.cpu:
        # ~TikTok upload quality: looks the same on a phone, half the size -> faster download to the phone
        venc = ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "hq", "-rc", "vbr", "-cq", "23", "-b:v", "0",
                "-maxrate", "9M", "-bufsize", "18M"]
    else:
        rff = args.ffmpeg or ffmpeg()
        venc = ["-c:v", "libx264", "-preset", "fast", "-crf", "19"]

    out = Path(args.out).resolve() if args.out else ROOT / "out" / f"{src.stem}_edit.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    if args.bench_null:
        run([rff, "-y", "-v", "error", "-stats", *inputs, "-/filter_complex", script.name,
             "-map", "[vout]", "-map", "[aout]", "-f", "null", "-"], cwd=wd)
        return
    if nvenc and not args.cpu and not args.ffmpeg:
        gpu_encode(wd, inputs, script.name, venc, W, H, fps, total, out, rff)
    else:
        run([rff, "-y", "-v", "error", "-stats", *inputs, "-/filter_complex", script.name,
             "-map", "[vout]", "-map", "[aout]", *venc, "-c:a", "aac", "-b:a", "192k", "-t", f"{total:.3f}",
             "-movflags", "+faststart", str(out)], cwd=wd)

    if args.no_checks:
        print(f"Done: {out}")
        return
    # ---------- check frames: just after cuts, and in the middle of every overlay/picture ----------
    chk = wd / "check"
    chk.mkdir(exist_ok=True)
    for old in chk.glob("*.jpg"):
        old.unlink()
    shots, t = [("cut", 0.3, "opening")], 0.0
    for i, sg in enumerate(segs[:-1]):
        t += sg["end"] - sg["start"]
        shots.append(("cut", t / speed + 0.12, f"cut {i + 1}"))
    shots = shots[:10]
    for k, tx in enumerate(texts):
        shots.append(("text", (tx["_s"] + tx["_e"]) / 2, f"text overlay {k}: {tx['text'][:40]}"))
    for k, im in enumerate(images):
        shots.append(("image", (im["_s"] + im["_e"]) / 2, f"picture {k}: {im.get('what', im['_path'].name)}"))
    from concurrent.futures import ThreadPoolExecutor
    manifest = []
    jobs = []
    for k, (kind, ts, label) in enumerate(shots[:24]):
        name = f"{kind}_{k:02d}_{ts:06.2f}s.jpg"
        jobs.append([ffmpeg(), "-y", "-v", "error", "-ss", f"{min(ts, total - 0.05):.2f}", "-i", str(out),
                     "-frames:v", "1", "-vf", "scale=360:-2", str(chk / name)])
        manifest.append({"file": name, "kind": kind, "t": round(ts, 2), "what": label})
    with ThreadPoolExecutor(8) as pool:  # one at a time this took ~20 s
        list(pool.map(lambda c: subprocess.run(c, capture_output=True), jobs))
    (chk / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False), encoding="utf-8")

    final = probe(out)
    print(f"Done: {out}  ({final['duration']:.1f}s, {final.get('width')}x{final.get('height')})  "
          f"check frames: {chk}")


if __name__ == "__main__":
    main()
