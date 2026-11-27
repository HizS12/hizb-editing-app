"""Background job queue.

Two kinds of job, both stored as JSON in work/jobs/ so they survive a restart:
- "style": analyze an example video -> recipe (structure, pacing, captions, overlays...)
- "edit":  transcribe raw clip -> Claude decides the cuts (copying a style recipe if one is chosen)
           -> cut -> render.
One job runs at a time, in upload order, so a style is always analyzed before the edit that uses it.
"""
import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INBOX, OUT, WORK = ROOT / "inbox", ROOT / "out", ROOT / "work"
JOBS = WORK / "jobs"
PY = sys.executable
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
sys.path.insert(0, str(ROOT / "tools"))
import analyze_style  # noqa: E402
import logos  # noqa: E402
import prefs  # noqa: E402  (app/prefs.py - same folder as this file)
import qa  # noqa: E402
from claude_util import ClaudeLimit, ask_json  # noqa: E402
from common import ffmpeg, probe  # noqa: E402

AGENT_RULES = ROOT / ".claude" / "agents" / "ugc-editor.md"

STYLES = {
    "auto": "Pick the pacing and length that suit the footage.",
    "tiktok": "Organic TikTok/Reels: fast pacing (max_gap ~0.25-0.3), 15-45s, strong hook in the first second.",
    "ad": "Paid UGC ad: 15-30s, fast pacing, hook -> problem -> product -> proof -> CTA. Cut anything else.",
    "testimonial": "Testimonial: calmer pacing (max_gap ~0.5-0.6), keep emotion and pauses after key moments.",
}

_q: "queue.Queue[str]" = queue.Queue()
_lock = threading.Lock()


# ---------- job storage ----------

def job_path(jid):
    return JOBS / f"{jid}.json"


def load(jid):
    return json.loads(job_path(jid).read_text(encoding="utf-8"))


def save(job):
    with _lock:
        tmp = job_path(job["id"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(job, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, job_path(job["id"]))


def update(job, **kw):
    now = time.time()
    if "step" in kw and kw["step"] != job.get("step"):  # how long each step took, for speed tuning
        job.setdefault("timings", []).append([job.get("step"), round(now - job.get("_step_t", job["created"]), 1)])
        job["_step_t"] = now
    job.update(kw, updated=now)
    save(job)


def list_jobs():
    jobs = []
    for p in JOBS.glob("*.json"):
        try:
            jobs.append(json.loads(p.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            pass
    return sorted(jobs, key=lambda j: j["created"], reverse=True)


def list_styles():
    return [j for j in list_jobs() if j.get("kind") == "style" and j["status"] == "done"]


def _new(kind, **fields):
    jid = time.strftime("%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    job = {"id": jid, "kind": kind, "status": "queued", "step": "Waiting in line", "progress": 0,
           "created": time.time(), "updated": time.time(), "result": None, "error": None, **fields}
    save(job)
    _q.put(jid)
    return job


def create_job(source: Path, name: str, notes: str, style: str, captions: bool, redo_of=None, style_id=None,
               logos=True, **extra):
    return _new("edit", name=name, source=str(source), notes=notes, style=style, captions=captions,
                redo_of=redo_of, style_id=style_id, logos=logos, **extra)


def create_style_job(example: Path, name: str):
    return _new("style", name=name, source=str(example), notes="", style="copy")


def delete_job(jid):
    job = load(jid)
    for p in (OUT / f"{jid}.mp4", OUT / f"{jid}.jpg", JOBS / f"{jid}.log", job_path(jid)):
        p.unlink(missing_ok=True)
    return job


# ---------- pipeline ----------

def run(cmd, log):
    log.write(f"\n$ {' '.join(map(str, cmd))}\n")
    log.flush()
    p = subprocess.run([str(c) for c in cmd], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                       creationflags=NO_WINDOW)
    if p.returncode:
        raise RuntimeError(f"{Path(str(cmd[1])).name} failed (exit {p.returncode}) - see log")


def agent_rules():
    text = AGENT_RULES.read_text(encoding="utf-8")
    return text.split("---", 2)[2] if text.startswith("---") else text


def poster(video, jid, at=0.5):
    subprocess.run([ffmpeg(), "-y", "-v", "error", "-ss", str(at), "-i", str(video), "-frames:v", "1",
                    "-vf", "scale=360:-2", str(OUT / f"{jid}.jpg")], creationflags=NO_WINDOW)


def ranges(s, n):
    """Sanitize 'a-b,c' word ranges coming back from Claude (keeps order)."""
    out = []
    for a, b in re.findall(r"(\d+)(?:\s*-\s*(\d+))?", str(s or "")):
        a, b = int(a), int(b or a)
        if 0 <= a <= b < n:
            out.append(f"{a}-{b}")
    return ",".join(out)


def clean_overlays(items, n):
    keep = ("text", "pos", "style", "font", "size", "color", "bg")
    out = []
    for ov in (items or [])[:8]:
        if not isinstance(ov, dict) or not str(ov.get("text", "")).strip():
            continue
        o = {k: ov[k] for k in keep if k in ov}
        o["text"] = re.sub(r"[\r\n]+", " ", str(o["text"]))[:120]
        if str(ov.get("from_word", "")).isdigit() and int(ov["from_word"]) < n:
            o["from_word"] = int(ov["from_word"])
            to = ov.get("to_word", ov["from_word"])
            o["to_word"] = min(int(to), n - 1) if str(to).isdigit() else o["from_word"]
        else:
            o["from"], o["to"] = float(ov.get("from", 0) or 0), float(ov.get("to", 3) or 3)
        out.append(o)
    return out


def decide(job, wd: Path, log, recipe=None):
    """Ask Claude (text only, no tools) for the edit decisions as JSON."""
    transcript = (wd / "transcript.txt").read_text(encoding="utf-8")
    n = len(json.loads((wd / "transcript.json").read_text(encoding="utf-8"))["words"])

    if recipe:
        r = {k: recipe.get(k) for k in ("name", "summary", "length_s", "structure", "pacing", "overlays", "analysis")}
        pics = [{k: a.get(k) for k in ("id", "what", "keyword", "from", "to")} for a in recipe.get("image_assets") or []]
        task = f"""COPY THE EDIT of an example video onto this creator's raw footage, beat for beat.
<example_recipe>
{json.dumps(r, indent=1, ensure_ascii=False)}
</example_recipe>
How to copy it:
- Map each beat of the example's structure to the best matching line(s) in the raw transcript, and put them
  in the SAME ORDER as the example (reorder if needed - e.g. pull a strong result line to the front as the hook).
  Use "keep" for this: word ranges in playback order. Anything not listed is cut (retakes, rambles, chatter).
- Aim for the example's length ({recipe.get('length_s')}s) - shorter is fine, never pad.
- Recreate every example overlay with the SAME role, position, timing pattern and look. Keep its text
  WORD FOR WORD (emoji included) whenever it's still true for what this creator says - only change the
  words that would be wrong (a different product, price or offer). Don't "improve" or reword it.
  Anchor overlays that sit on a spoken line to words with from_word/to_word; the opening hook uses from/to seconds.
  Overlays that would be on screen at the same time must not say the same thing twice.
- Every keep range must START at the beginning of a phrase and END at the end of a phrase (each line of
  the transcript is one phrase). Never end a range in the middle of a sentence or a list.
- Use max_gap 0.12-0.2: the creator wants zero dead air.
- Pictures cut out of the example. Place them EXACTLY the way the example uses them: each one appears when
  THIS creator says the matching thing (its "keyword"), and stays up for as long as it does in the example -
  if the example builds a stack (e.g. colour cards that pile up and reset each round), keep earlier ones up
  while later ones appear, and take them all down where the example resets. Use every picture that has a
  match; skip only ones whose keyword the creator never says.
- Do NOT add text overlays the example doesn't have, and never retype what a picture already shows.
{json.dumps(pics, indent=1, ensure_ascii=False) if pics else "(none)"}"""
        schema = f"""{{
  "keep": "word ranges in playback order, e.g. \\"88-97,12-40,60-75\\"",
  "max_gap": 0.12-0.2,
  "overlays": [{{"text": "...", "from_word": i, "to_word": j}} or {{"text": "...", "from": s, "to": s}},
               plus "pos", "style", "font", "size", "color", "bg" copied from the matching example overlay],
  "images": [{{"id": "img_0", "from_word": i, "to_word": j}}],
  "brands": [{{"name": "Drop Magic", "domain": "dropmagic.ai", "keywords": ["drop magic", "dropmagic"]}}],
  "fixes": {{"<word index>": "<correct spelling>"}},
  "summary": ["one short line per decision: which raw line fills which example beat, what was cut"],
  "hook_alternatives": ["2 other hook overlay texts"]
}}"""
    else:
        task = f"""<style>{STYLES.get(job['style'], STYLES['auto'])}</style>
Drop ranges must cover whole phrases (each transcript line is one phrase) - never cut mid-sentence.
The creator wants zero dead air: keep max_gap at 0.12-0.25."""
        schema = """{
  "drop": "word index ranges to cut, e.g. \\"0-6,41-58\\" (retakes, false starts, rambles, pre-roll chatter); \\"\\" for none",
  "max_gap": 0.12-0.25,
  "hook": "3-7 word on-screen hook text for the first seconds, or \\"\\"",
  "aspect": "9:16" | "4:5" | "1:1" | "16:9",
  "fit": "crop" | "blur",
  "caption_words": 2 or 3,
  "brands": [{"name": "Drop Magic", "domain": "dropmagic.ai", "keywords": ["drop magic", "dropmagic"]}],
  "fixes": {"<word index>": "<correct spelling>"},
  "images": [{"id": "proof:<id>", "from_word": i, "to_word": j}],
  "summary": ["one short line per editorial decision, written for the creator"],
  "hook_alternatives": ["2 other hook texts"]
}"""

    # The creator's own proof screenshots (uploaded from the phone): show them where they talk results.
    proofs = prefs.proof_list()
    if proofs:
        task += ("\n- The creator's OWN proof screenshots, uploaded by them. Show one (\"images\": "
                 "{\"id\": \"proof:<id>\", \"from_word\", \"to_word\"}) while they talk about the result it shows "
                 "(sales, views, earnings, a review); skip any that don't fit:\n"
                 + json.dumps([{"id": f"proof:{p['id']}", "shows": p["label"]} for p in proofs], ensure_ascii=False))

    # Chat fix: start from the previous version and change ONLY what the creator asked for.
    rev = job.get("revise")
    if rev and rev.get("prev"):
        prev = json.loads(json.dumps({k: rev["prev"].get(k) for k in (
            "keep", "drop", "max_gap", "hook", "overlays", "images", "caption_words", "aspect", "fit",
            "caption_scale", "caption_pos") if rev["prev"].get(k) not in (None, "", [])}))  # copy: don't touch job data
        for im in prev.get("images") or []:
            im.pop("path", None)
            im.pop("video", None)
        task += f"""

THIS IS A REVISION of an edit the creator already watched. Their earlier requests, oldest first:
{json.dumps(rev.get("history", []), ensure_ascii=False)}
The previous version's decisions:
{json.dumps(prev, ensure_ascii=False)}
Return the SAME decisions with ONLY the change asked for in <creator_notes> applied. Don't re-think,
reorder or re-time anything they didn't ask about. Caption size requests -> "caption_scale" (1.0 = same,
1.25 = bigger, 0.8 = smaller, relative to the previous version's). Caption position -> "caption_pos"
(0 = top .. 1 = bottom). Summary: one line per thing you changed, nothing else."""
        schema = schema.rstrip().rstrip("}") + ',\n  "caption_scale": 0.6-1.8,\n  "caption_pos": 0.3-0.9 or null\n}'

    prompt = f"""You are the editor described below, but in this run you cannot use tools.
Read the transcript and return ONLY a JSON object with your edit decisions - no prose, no code fences.

<editor_rules>
{agent_rules()}
</editor_rules>

{task}
<creator_notes>{job['notes'] or '(none)'}</creator_notes>

<transcript>
{transcript}
</transcript>

JSON schema:
{schema}
Word indices go from 0 to {n - 1}. Never cut the product name, price, offer or discount code.
"brands": every product, app, tool or website the creator names that ISN'T a big platform (TikTok,
Shopify, AliExpress, Instagram, YouTube, ChatGPT, Claude... are handled already), with its real website
domain and the ways it appears in the transcript. Leave it empty if there are none or you don't know the domain."""

    d = ask_json(prompt, cwd=JOBS, log=log)
    out = {
        # The creator asked for no dead air at all, so pauses are capped tight whatever Claude picks.
        "max_gap": min(max(float(d.get("max_gap", 0.2) or 0.2), 0.12), 0.25),
        "fixes": {int(k): str(v)[:40] for k, v in (d.get("fixes") or {}).items()
                  if str(k).isdigit() and int(k) < n},
        "summary": [str(s)[:240] for s in (d.get("summary") or [])][:12],
        "hook_alternatives": [str(s)[:80] for s in (d.get("hook_alternatives") or [])][:3],
        "brands": [{"name": str(b["name"])[:40],
                    "domain": re.sub(r"[^a-z0-9.-]", "", str(b.get("domain", "")).lower())[:60],
                    "keywords": [str(k)[:40] for k in (b.get("keywords") or [])][:6]}
                   for b in (d.get("brands") or [])[:8] if isinstance(b, dict) and b.get("name")],
    }
    try:
        cs = float(d.get("caption_scale") or 1.0)
        out["caption_scale"] = round(min(max(cs, 0.6), 1.8), 3) * float((rev or {}).get("prev", {}).get("caption_scale") or 1.0)
    except (TypeError, ValueError):
        out["caption_scale"] = float((rev or {}).get("prev", {}).get("caption_scale") or 1.0)
    try:
        out["caption_pos"] = min(max(float(d["caption_pos"]), 0.3), 0.9) if d.get("caption_pos") is not None else \
            (rev or {}).get("prev", {}).get("caption_pos")
    except (TypeError, ValueError):
        out["caption_pos"] = None
    proof_by_id = {f"proof:{p['id']}": p for p in proofs}
    proof_imgs = []
    for im in (d.get("images") or [])[:20]:
        p = proof_by_id.get(str(im.get("id")))
        if p and str(im.get("from_word", "")).isdigit() and int(im["from_word"]) < n:
            to = im.get("to_word", im["from_word"])
            proof_imgs.append({"path": str(prefs.PROOF / p["file"]), "what": f"proof: {p['label']}", "pos": "center",
                               "width": 0.62, "from_word": int(im["from_word"]),
                               "to_word": min(int(to), n - 1) if str(to).isdigit() else int(im["from_word"])})
    if recipe:
        out["keep"] = ranges(d.get("keep"), n)
        out["overlays"] = clean_overlays(d.get("overlays"), n)
        assets = {a["id"]: a for a in recipe.get("image_assets") or []}
        out["images"] = []
        for im in (d.get("images") or [])[:20]:
            a = assets.get(str(im.get("id")))
            if a and str(im.get("from_word", "")).isdigit() and int(im["from_word"]) < n:
                to = im.get("to_word", im["from_word"])
                item = {"path": a["file"], "what": a["what"], "from_word": int(im["from_word"]),
                        "to_word": min(int(to), n - 1) if str(to).isdigit() else int(im["from_word"])}
                if a.get("box"):  # exactly where (and how big) it was in the example
                    x0, y0, x1, y1 = a["box"]
                    item.update(pos="abs", x=x0, y=y0, width=x1 - x0, badge=True)
                else:
                    item.update(pos=a.get("pos", "top"), width=a.get("width", 0.5))
                if a.get("video"):
                    item["video"] = a["video"]
                out["images"].append(item)
        out["hook"] = next((o["text"] for o in out["overlays"] if "from" in o and o["from"] < 1), "")
    else:
        out.update(
            drop=ranges(d.get("drop"), n),
            hook=re.sub(r"[\r\n]+", " ", str(d.get("hook") or ""))[:80],
            aspect=d.get("aspect") if d.get("aspect") in ("9:16", "4:5", "1:1", "16:9") else "9:16",
            fit=d.get("fit") if d.get("fit") in ("crop", "blur") else "crop",
            caption_words=2 if str(d.get("caption_words")) == "2" else 3,
            images=[],
        )
    out["images"] = out.get("images", []) + proof_imgs
    return out


def logo_images(wd: Path, brands, taken, log):
    """Brand logo pop-ups at the moments the creator says a brand (first mention, then again only if
    it comes back much later). Skips moments that already have a picture."""
    words = json.loads((wd / "transcript.json").read_text(encoding="utf-8"))["words"]
    edl = json.loads((wd / "edl.json").read_text(encoding="utf-8"))
    seq = [i for s in edl["segments"] for i in s["words"]]  # playback order
    pos = {i: k for k, i in enumerate(seq)}
    busy = [(pos[t["from_word"]], pos.get(t.get("to_word", t["from_word"]), pos[t["from_word"]]))
            for t in taken if t.get("from_word") in pos]
    out, last_shown = [], {}
    hits = sorted((pos[i], name, n) for name, i, n in logos.find_mentions(words, logos.catalog(brands)) if i in pos)
    for p, name, n in hits:
        if len(out) >= 10 or (name in last_shown and p - last_shown[name] < 60):  # ~60 words = ~15-20 s
            continue
        a, b = p, min(p + n + 4, len(seq) - 1)
        if any(a <= y + 1 and x <= b + 1 for x, y in busy):
            continue
        path = logos.logo_for(name, brands)
        if not path:
            log.write(f"no logo for {name}\n")
            continue
        out.append({"path": str(path), "what": f"{name} logo", "pos": "side", "width": 0.2, "badge": True,
                    "from_word": seq[a], "to_word": seq[b]})
        busy.append((a, b))
        last_shown[name] = p
    return out


QUICK = {  # chat-fix buttons that don't need Claude: applied straight onto the previous version
    "bigger captions": {"caption_scale": 1.25}, "smaller captions": {"caption_scale": 0.8},
    "captions higher": {"caption_pos_delta": -0.12}, "captions lower": {"caption_pos_delta": 0.1},
    "no captions": {"captions_off": True}, "faster pacing": {"max_gap": 0.12},
}


def quick_revision(job):
    """The previous version's decisions with a quick-button change applied - or None if the request
    needs Claude to understand it."""
    rev = job.get("revise") or {}
    change = QUICK.get(re.sub(r"\s+", " ", (job.get("notes") or "").strip().lower()))
    if change is None or not rev.get("prev"):
        return None
    d = json.loads(json.dumps(rev["prev"]))
    for k in ("before", "after", "checks", "copied", "cannot_copy", "speed", "logos", "music", "music_missing"):
        d.pop(k, None)
    d.setdefault("fixes", {})
    d["fixes"] = {int(k): v for k, v in d["fixes"].items()}
    d.setdefault("images", [])
    d.setdefault("overlays", [])
    if "caption_scale" in change:
        d["caption_scale"] = round(float(d.get("caption_scale") or 1.0) * change["caption_scale"], 3)
    if "caption_pos_delta" in change:
        base = d.get("caption_pos") or prefs.get_settings()["caption_pos"]
        d["caption_pos"] = round(min(max(base + change["caption_pos_delta"], 0.3), 0.9), 3)
    if change.get("captions_off"):
        d["captions_off"] = True
    if "max_gap" in change:
        d["max_gap"] = change["max_gap"]
    d["summary"] = [f"Applied “{job['notes']}” on top of the previous version - nothing else changed."]
    return d


def match_speed(recipe, wd):
    """Speed up (max 1.15x) only if the cut is noticeably less dense than the example."""
    target = (recipe.get("analysis") or {}).get("words_per_sec")
    edl = json.loads((wd / "edl.json").read_text(encoding="utf-8"))
    dur = sum(s["end"] - s["start"] for s in edl["segments"])
    words = sum(len(s["words"]) for s in edl["segments"])
    if not target or not dur or not words:
        return 1.0
    ratio = target / (words / dur)
    return round(min(ratio, 1.08), 3) if ratio > 1.03 else 1.0  # more than ~8% starts to sound sped up


def visual_check(wd: Path, style, log):
    """Claude looks at frames after every cut and in the middle of every overlay/picture and names
    concrete problems; the fixes are applied here. Returns the list of fixes applied."""
    man = json.loads((wd / "check" / "manifest.json").read_text(encoding="utf-8"))
    texts, images = style.get("overlays") or [], style.get("images") or []
    listing = "\n".join(f"- check/{m['file']} ({m['what']}, at {m['t']}s)" for m in man)
    v = ask_json(f"""You are QA for a short-form video edit. Use the Read tool on every frame listed below.
{listing}
Text overlays (index: text): {json.dumps({k: t.get('text') for k, t in enumerate(texts)}, ensure_ascii=False)}
Pictures (index: what): {json.dumps({k: i.get('what') for k, i in enumerate(images)}, ensure_ascii=False)}
Look for: text or pictures overlapping each other or the captions; a picture covering the speaker's face;
a picture that doesn't match what's being said or looks broken/cropped badly; unreadable text; a picture
or overlay that's the wrong size. Ignore things that look fine - only report real problems.
Return ONLY JSON: {{"issues": [{{"file": "...", "problem": "...", "fix": "drop_image|drop_text|move_text_center|move_image_center|move_image_side|shrink_image|none", "index": k}}]}}
Prefer moving or shrinking a picture over dropping it; drop only if it's wrong or broken.""",
                 cwd=wd, tools="Read", log=log, model="sonnet")
    applied, drop_i, drop_t = [], set(), set()
    for it in v.get("issues") or []:
        fix, k = it.get("fix"), it.get("index")
        if not isinstance(k, int):
            continue
        if fix == "drop_image" and k < len(images):
            drop_i.add(k)
        elif fix == "drop_text" and k < len(texts):
            drop_t.add(k)
        elif fix == "move_text_center" and k < len(texts):
            texts[k]["pos"] = "center"
        elif fix == "move_image_center" and k < len(images):
            images[k]["pos"] = "center"
        elif fix == "move_image_side" and k < len(images):
            images[k]["pos"], images[k]["width"] = "side", min(float(images[k].get("width", 0.5)), 0.25)
        elif fix == "shrink_image" and k < len(images):
            images[k]["width"] = round(float(images[k].get("width", 0.5)) * 0.75, 3)
        else:
            continue
        applied.append(f"{it.get('problem', '')} -> {fix.replace('_', ' ')}")
    style["overlays"] = [t for k, t in enumerate(texts) if k not in drop_t]
    style["images"] = [i for k, i in enumerate(images) if k not in drop_i]
    return applied


def render_with_checks(job, wd: Path, out: Path, style, log):
    """Check it like an editor would before handing it over - cheaply:
    1. re-listen on an AUDIO-ONLY render (~10 s, not a full video render): re-transcribe it, confirm
       any missing word against the raw audio, extend genuinely clipped cuts (up to 2 rounds);
    2. render the video once;
    3. re-look: Claude reviews frames at every cut/overlay/picture; only real fixes cost a re-render."""
    sf = wd / f"style_{job['id']}.json"
    sf.write_text(json.dumps(style, indent=1, ensure_ascii=False), encoding="utf-8")
    checks = {"renders": 0, "clipped_words_fixed": 0, "visual_fixes": [], "dead_air": None, "word_match": None}
    aud = wd / "_audio_check.m4a"
    for rnd in range(3):
        update(job, step="Checking the cuts: listening for cut-off words and dead air", progress=62 + rnd * 4)
        try:
            run([PY, "tools/render.py", wd, "--style", sf, "--audio-only", "--out", aud], log)
            checks["dead_air"] = qa.dead_air(aud, wd, **qa.same_scale(wd, aud))
            words = qa.clipped_words(wd, aud)
            checks["word_match"] = words["match"]
            n = qa.repair_clips(wd, words["clipped"]) if rnd < 2 else 0
            if n:
                checks["clipped_words_fixed"] += n
                log.write(f"QA round {rnd}: extended {n} clipped cuts\n")
                continue
        except Exception as e:
            log.write(f"audio QA failed: {e!r}\n")
        break
    aud.unlink(missing_ok=True)

    for rnd in range(2):
        sf.write_text(json.dumps(style, indent=1, ensure_ascii=False), encoding="utf-8")
        update(job, step="Rendering on the graphics card" if rnd == 0 else "Re-rendering with layout fixes",
               progress=75 if rnd == 0 else 92)
        run([PY, "tools/render.py", wd, "--out", out, "--style", sf], log)
        checks["renders"] += 1
        bad = qa.bad_frames(wd, out, float(style.get("speed") or 1.0))
        if bad:  # never hand over a glitched video: fall back to the plain CPU render once
            log.write(f"broken frames at {bad} - re-rendering on the CPU\n")
            update(job, step="Fixing a glitch in the render", progress=90)
            run([PY, "tools/render.py", wd, "--out", out, "--style", sf, "--cpu"], log)
            checks["renders"] += 1
            bad = qa.bad_frames(wd, out, float(style.get("speed") or 1.0))
            checks["broken_frames"] = bad
        if rnd:
            break
        update(job, step="Checking: looking at every cut and overlay", progress=88)
        try:
            fixes = visual_check(wd, style, log)
        except Exception as e:
            log.write(f"visual QA failed: {e!r}\n")
            fixes = []
        checks["visual_fixes"] = fixes
        if not fixes:
            break
    return checks


def process_style(job, log):
    src = Path(job["source"])
    update(job, status="running", step="Watching the example video", progress=10)
    wd, analysis = analyze_style.measure(src)
    update(job, step="Claude is breaking down the edit", progress=45)
    recipe = analyze_style.make_recipe(wd, analysis, name=job["name"], log=log)
    poster(src, job["id"], at=min(1.0, analysis["duration"] / 3))
    update(job, status="done", step="Style learned", progress=100, result={"recipe": recipe})


def process_edit(job, log):
    src = Path(job["source"])
    wd = WORK / src.stem
    wd.mkdir(parents=True, exist_ok=True)
    out = OUT / f"{job['id']}.mp4"

    recipe = None
    if job.get("style_id"):
        try:
            sj = load(job["style_id"])
        except FileNotFoundError:
            raise RuntimeError("The example style was deleted.")
        if sj["status"] != "done":
            raise RuntimeError("Couldn't learn the example video's style: " + (sj.get("error") or sj["status"]))
        recipe = sj["result"]["recipe"]

    update(job, status="running", step="Listening to your video", progress=10)
    ahead = _pre.pop(src.stem, None)
    if ahead:
        ahead.join()  # it was transcribed while the example was analyzed
    if not (wd / "transcript.json").exists():
        run([PY, "tools/transcribe.py", src], log)

    d = quick_revision(job)  # quick chat buttons ("Bigger captions"...) don't need Claude at all
    if d is None:
        update(job, step=f"Claude is copying “{recipe['name']}”" if recipe else
               "Claude is making your change" if job.get("revise") else "Claude is picking the best cuts", progress=40)
        try:
            d = decide(job, wd, log, recipe)
        except Exception as e:
            log.write(f"decision failed: {e!r}\n")
            if job.get("revise") or recipe:
                # A fix request or a copied example can't be done without Claude - a basic auto cut would
                # throw away the example's look. Say why instead, so the user can retry.
                hint = " Try again after it resets." if isinstance(e, ClaudeLimit) else ""
                raise RuntimeError(f"{e}{hint}")
            # Plain edit: still deliver a tightened, captioned cut, and say why it's basic.
            why = str(e) if isinstance(e, ClaudeLimit) else "Claude was unavailable"
            d = {"drop": "", "keep": "", "max_gap": 0.2, "hook": "", "aspect": "9:16", "fit": "crop",
                 "caption_words": 3, "fixes": {}, "overlays": [], "images": [],
                 "summary": [f"Basic edit only ({why}): removed pauses and filler words. "
                             "Redo it later for hook choice and retake removal."],
                 "hook_alternatives": []}

    if d["fixes"]:
        tj = wd / "transcript.json"
        t = json.loads(tj.read_text(encoding="utf-8"))
        for i, w in d["fixes"].items():
            t["words"][i]["w"] = w
        tj.write_text(json.dumps(t, indent=1, ensure_ascii=False), encoding="utf-8")

    update(job, step="Cutting", progress=55)
    pacing = (recipe or {}).get("pacing") or {}
    gap = min(d["max_gap"], float(pacing.get("max_gap") or d["max_gap"])) if recipe else d["max_gap"]
    plan = [PY, "tools/plan.py", wd, "--max-gap", gap]
    if recipe:
        shot = float(pacing.get("avg_shot_s") or 0)
        if 0.6 < shot < 4 and (pacing.get("punch_in") or {}).get("enabled"):
            plan += ["--max-shot", round(shot * 1.15, 2)]  # recreate the example's cut rhythm
        if d.get("keep"):
            plan += ["--keep", d["keep"]]
    elif d.get("drop"):
        plan += ["--drop", d["drop"]]
    run(plan, log)

    if recipe:
        style = {"captions": dict(recipe.get("captions") or {}), "overlays": d["overlays"],
                 "images": d.get("images") or [], "punch_in": (recipe.get("pacing") or {}).get("punch_in"),
                 "framing": recipe.get("framing"), "speed": match_speed(recipe, wd)}
        d["speed"] = style["speed"]
    else:
        style = {"captions": {"words": d["caption_words"]}, "framing": {"aspect": d["aspect"], "fit": d["fit"]},
                 "images": d.get("images") or [],
                 "overlays": [{"text": d["hook"], "from": 0, "to": 3, "pos": "top", "style": "box"}] if d["hook"] else []}

    # Phone settings (caption size/position, music) + chat-fix adjustments ("bigger captions").
    s = prefs.get_settings()
    cap = style.setdefault("captions", {})
    if not recipe:  # a copied example keeps the example's caption look; own edits use your settings
        cap["size"] = prefs.CAPTION_SIZES.get(s["caption_size"], 0.085)
        cap["pos"] = s["caption_pos"]
    if d.get("caption_scale") and abs(d["caption_scale"] - 1.0) > 0.01:
        cap["size"] = round(float(cap.get("size") or 0.085) * d["caption_scale"], 4)
    if d.get("caption_pos") is not None:
        cap["pos"] = d["caption_pos"]
    if not job["captions"] or d.get("captions_off"):
        cap["enabled"] = False
    chosen = prefs.MUSIC / s["music"] if s.get("music") else None
    if chosen and chosen.is_file() and not recipe:
        style["music"], style["music_vol"] = str(chosen), s["music_vol"]
        d["music"] = chosen.name
    # Copying an example = look like the example: brand logos only if the example itself pops up logos.
    want_logos = job.get("logos", True) and (
        not recipe or any(c.get("kind") == "logo" for c in recipe.get("image_overlays") or []))
    if recipe and (recipe.get("music") or {}).get("has_music"):
        tracks = sorted(p for p in prefs.MUSIC.glob("*") if p.suffix.lower() in (".mp3", ".m4a", ".wav", ".aac", ".ogg"))
        pick = chosen if chosen and chosen.is_file() else (tracks[0] if tracks else None)
        if pick:
            style["music"], style["music_vol"] = str(pick), s["music_vol"]
            d["music"] = pick.name
        else:
            d["music_missing"] = (recipe.get("music") or {}).get("vibe") or "a quiet music bed"
    if want_logos:
        try:
            placed = logo_images(wd, d.get("brands"), style.get("images") or [], log)
            style["images"] = (style.get("images") or []) + placed
            d["logos"] = [p["what"].removesuffix(" logo") for p in placed]
        except Exception as e:  # logos are a bonus; never fail the edit over them
            log.write(f"logo placement failed: {e!r}\n")
    checks = render_with_checks(job, wd, out, style, log)

    poster(out, job["id"])
    before, after = probe(src)["duration"], probe(out)["duration"]
    result = {"before": round(before, 1), "after": round(after, 1), **d, "checks": checks}
    if recipe:
        result["copied"] = recipe.get("name")
        result["cannot_copy"] = recipe.get("cannot_copy") or []
    update(job, status="done", step="Ready", progress=100, result=result)


_pre = {}  # source stem -> thread transcribing it ahead of time


def pretranscribe(source):
    """Transcribe a waiting clip in the background (e.g. while its example is being analyzed)."""
    stem = Path(source).stem
    if stem in _pre or (WORK / stem / "transcript.json").exists():
        return
    t = threading.Thread(target=subprocess.run, daemon=True,
                         args=([PY, "tools/transcribe.py", source],),
                         kwargs={"cwd": ROOT, "capture_output": True, "creationflags": NO_WINDOW})
    t.start()
    _pre[stem] = t


def process(jid):
    job = load(jid)
    if job.get("kind") == "style":  # the edit waiting on this example can start listening right away
        for j in list_jobs():
            if j.get("kind") == "edit" and j["status"] == "queued" and j.get("style_id") == jid:
                pretranscribe(j["source"])
    with open(JOBS / f"{jid}.log", "a", encoding="utf-8") as log:
        try:
            (process_style if job.get("kind") == "style" else process_edit)(job, log)
        except Exception as e:
            log.write(traceback.format_exc())
            update(job, status="error", step="Failed", error=str(e))
    if job.get("kind") == "edit":  # ping the phone (only phones that turned notifications on)
        r = job.get("result") or {}
        v = f" (version {job['version']})" if job.get("version") else ""
        msg = (("Your edit is ready ✓" + v, f"{r.get('before')}s → {r.get('after')}s · tap to watch and save")
               if job["status"] == "done" else ("Edit failed", (job.get("error") or "")[:120]))
        threading.Thread(target=prefs.notify, args=msg, kwargs={"tag": job["id"]}, daemon=True).start()


def _loop():
    # Keep the PC from sleeping while the app is running (the screen can still turn off).
    if os.name == "nt":
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
    while True:
        jid = _q.get()
        try:
            process(jid)
        except Exception:
            traceback.print_exc()


def start():
    for d in (INBOX, OUT, JOBS):
        d.mkdir(parents=True, exist_ok=True)
    # Re-queue anything interrupted by a restart (oldest first, so styles precede their edits).
    for j in reversed(list_jobs()):
        if j["status"] in ("queued", "running"):
            j["status"], j["step"], j["progress"] = "queued", "Waiting in line", 0
            j.setdefault("kind", "edit")
            save(j)
            _q.put(j["id"])
    threading.Thread(target=_loop, daemon=True).start()
