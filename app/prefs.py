"""Things the user sets from the phone: default edit settings, music tracks, their own proof
screenshots, and phone notifications (Web Push) for finished edits."""
import json
import re
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
SETTINGS = ROOT / "work" / "settings.json"
SUBS = ROOT / "work" / "push_subs.json"
MUSIC = ROOT / "assets" / "music"
PROOF = ROOT / "assets" / "proof"
FRONT_DOOR = "https://hizb-editing-app.vercel.app"

CAPTION_SIZES = {"S": 0.07, "M": 0.085, "L": 0.105}
DEFAULTS = {
    "default_style": "auto",   # auto | tiktok | ad | testimonial | s:<saved style id>
    "captions": True,
    "caption_size": "M",       # S / M / L
    "caption_pos": 0.70,       # 0 = top .. 1 = bottom
    "logos": True,
    "music": None,             # file name in assets/music, or None
    "music_vol": 0.10,
}
_lock = threading.Lock()


def get_settings():
    try:
        saved = json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        saved = {}
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


def save_settings(changes):
    s = get_settings()
    for k, v in changes.items():
        if k not in DEFAULTS:
            continue
        if k == "caption_size" and v not in CAPTION_SIZES:
            continue
        if k in ("caption_pos", "music_vol"):
            v = min(max(float(v), 0.0 if k == "music_vol" else 0.3), 0.9 if k == "caption_pos" else 0.5)
        if k in ("captions", "logos"):
            v = bool(v)
        if k == "music" and v and not (MUSIC / Path(str(v)).name).is_file():
            continue
        s[k] = v
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(s, indent=1), encoding="utf-8")
    return s


def music_tracks():
    MUSIC.mkdir(parents=True, exist_ok=True)
    return sorted(p.name for p in MUSIC.iterdir() if p.suffix.lower() in (".mp3", ".m4a", ".wav", ".aac", ".ogg"))


def proof_list():
    f = PROOF / "proof.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else []


def add_proof(label, png: Path):
    PROOF.mkdir(parents=True, exist_ok=True)
    items = proof_list()
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:30] or "proof"
    n = 1
    while (PROOF / f"{slug}.png").exists():
        n += 1
        slug = f"{slug.rsplit('-', 1)[0]}-{n}"
    png.replace(PROOF / f"{slug}.png")
    items.append({"id": slug, "label": label[:80], "file": f"{slug}.png"})
    (PROOF / "proof.json").write_text(json.dumps(items, indent=1), encoding="utf-8")
    return items


def delete_proof(pid):
    items = [i for i in proof_list() if i["id"] != pid]
    (PROOF / f"{pid}.png").unlink(missing_ok=True)
    (PROOF / "proof.json").write_text(json.dumps(items, indent=1), encoding="utf-8")
    return items


# ---------- phone notifications ----------

def push_public_key():
    return (APP / "vapid_public.txt").read_text(encoding="utf-8").strip()


def _subs():
    try:
        return json.loads(SUBS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def add_subscription(sub):
    if not isinstance(sub, dict) or not str(sub.get("endpoint", "")).startswith("https://"):
        raise ValueError("bad subscription")
    with _lock:
        subs = [s for s in _subs() if s.get("endpoint") != sub["endpoint"]] + [sub]
        SUBS.parent.mkdir(parents=True, exist_ok=True)
        SUBS.write_text(json.dumps(subs), encoding="utf-8")
    return len(subs)


def notify(title, body, tag=None):
    """Send to every phone that turned notifications on; drop phones that unsubscribed."""
    from pywebpush import WebPushException, webpush
    payload = json.dumps({"title": title, "body": body, "tag": tag or "ugc", "url": "/"})
    keep = []
    for s in _subs():
        try:
            webpush(s, payload, vapid_private_key=str(APP / "vapid_private.pem"),
                    vapid_claims={"sub": FRONT_DOOR}, ttl=3600)
            keep.append(s)
        except WebPushException as e:
            if getattr(e, "response", None) is None or e.response.status_code not in (404, 410):
                keep.append(s)  # temporary problem - keep the phone
        except Exception:
            keep.append(s)
    with _lock:
        SUBS.write_text(json.dumps(keep), encoding="utf-8")
