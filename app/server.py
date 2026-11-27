"""Phone web app: upload from the gallery, the laptop edits, watch/save the result.

    .venv\\Scripts\\python.exe app\\server.py          (or: start-phone-app.ps1)

Every API call needs the access key (app/secret.txt), sent as ?k=, an X-Key header, or cookie.
"""
import html
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

sys.path.insert(0, str(Path(__file__).parent))
import prefs  # noqa: E402
import tunnel  # noqa: E402
import worker  # noqa: E402

APP_DIR = Path(__file__).resolve().parent
STATIC = APP_DIR / "static"
SECRET_FILE = APP_DIR / "secret.txt"
PORT = int(os.environ.get("UGC_PORT", "8765"))
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".3gp"}
PARTS = worker.INBOX / ".parts"  # chunked uploads in progress
MAX_UPLOAD = 8 * 1024 ** 3
MAX_CHUNK = 64 * 1024 ** 2  # Cloudflare caps a single request at 100 MB; the phone sends 10 MB pieces


def access_key():
    if not SECRET_FILE.exists():
        SECRET_FILE.write_text(secrets.token_urlsafe(16), encoding="utf-8")
    return SECRET_FILE.read_text(encoding="utf-8").strip()


KEY = access_key()
PIN_FILE = APP_DIR / "pin.txt"


def access_pin():
    """6-digit PIN typed once per phone (instead of the long key). Swapped for the key on success."""
    if not PIN_FILE.exists():
        PIN_FILE.write_text(f"{secrets.randbelow(10 ** 6):06d}", encoding="utf-8")
    return PIN_FILE.read_text(encoding="utf-8").strip()


PIN = access_pin()
_pin_fails: dict = {}  # who -> [timestamps of wrong PINs]
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


FRONT_DOOR = os.environ.get("UGC_FRONT_DOOR", "https://hizb-editing-app.vercel.app")
# The permanent Vercel app (and its preview deployments) call this API from the browser.
CORS_OK = re.compile(r"^https://hizb-editing-app(-[a-z0-9-]+)?\.vercel\.app$")
CORS_HEADERS = {"Access-Control-Allow-Headers": "X-Key, Content-Type",
                "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                "Access-Control-Max-Age": "600", "Vary": "Origin"}


@app.middleware("http")
async def require_key(request: Request, call_next):
    origin = request.headers.get("origin", "")
    cors = {"Access-Control-Allow-Origin": origin, **CORS_HEADERS} if CORS_OK.match(origin) else {}
    if request.method == "OPTIONS" and request.url.path.startswith("/api/"):  # browser preflight, no key
        return Response(status_code=204 if cors else 403, headers=cors)
    if request.url.path.startswith("/api/") and request.url.path != "/api/login":
        k = request.query_params.get("k") or request.headers.get("x-key") or request.cookies.get("k")
        if not k or not secrets.compare_digest(k, KEY):
            return JSONResponse({"error": "bad key"}, status_code=401, headers=cors)
    response = await call_next(request)
    for h, v in cors.items():
        response.headers[h] = v
    return response


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC / "index.html").read_text(encoding="utf-8")


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    return FileResponse(STATIC / "sw.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/icon.png")
def icon():
    return FileResponse(STATIC / "icon.png", media_type="image/png")


@app.get("/api/jobs")
def jobs():
    return [public(j) for j in worker.list_jobs()]


def public(j):
    out = {k: j.get(k) for k in ("id", "kind", "name", "notes", "style", "style_id", "status", "step",
                                 "progress", "created", "result", "error", "version", "redo_of")}
    out["kind"] = out["kind"] or "edit"
    if out["style_id"]:
        try:
            out["style_name"] = worker.load(out["style_id"])["name"]
        except FileNotFoundError:
            out["style_name"] = None
    return out


def inbox_path(name, prefix=""):
    name = Path(name or "video.mp4").name
    ext = Path(name).suffix.lower() or ".mp4"
    if ext not in VIDEO_EXT:
        raise HTTPException(400, f"“{name}” doesn't look like a video file.")
    safe = re.sub(r"[^\w.-]+", "_", Path(name).stem)[:40] or "video"
    return worker.INBOX / f"{time.strftime('%Y%m%d-%H%M%S')}_{prefix}{safe}{ext}", name


def save_upload(file: UploadFile, prefix=""):
    dest, name = inbox_path(file.filename, prefix)
    with open(dest, "wb") as fh:
        shutil.copyfileobj(file.file, fh, length=4 * 1024 * 1024)
    return dest, name


# ---- chunked uploads: start -> PUT pieces at offsets (retryable) -> referenced by POST /api/jobs ----

def part_meta(uid):
    if not re.fullmatch(r"[0-9a-f]{32}", uid or ""):
        raise HTTPException(404, "No such upload")
    meta = PARTS / f"{uid}.json"
    if not meta.exists():
        raise HTTPException(404, "Upload expired - please try again")
    return json.loads(meta.read_text(encoding="utf-8"))


@app.post("/api/uploads")
def upload_start(name: str = Form(...), size: int = Form(...)):
    inbox_path(name)  # validates the extension early
    if not 0 < size <= MAX_UPLOAD:
        raise HTTPException(400, "Video is too big (max 8 GB).")
    PARTS.mkdir(parents=True, exist_ok=True)
    for old in PARTS.glob("*"):  # forget abandoned uploads after a day
        if time.time() - old.stat().st_mtime > 86400:
            old.unlink(missing_ok=True)
    uid = secrets.token_hex(16)
    (PARTS / f"{uid}.json").write_text(json.dumps({"name": name, "size": size}), encoding="utf-8")
    with open(PARTS / f"{uid}.part", "wb") as fh:
        fh.truncate(size)
    return {"id": uid}


@app.put("/api/uploads/{uid}")
async def upload_chunk(uid: str, request: Request, offset: int = 0):
    meta = part_meta(uid)
    if not 0 <= offset < meta["size"]:
        raise HTTPException(400, "Bad offset")
    written = 0
    with open(PARTS / f"{uid}.part", "r+b") as fh:
        fh.seek(offset)
        async for chunk in request.stream():
            written += len(chunk)
            if written > MAX_CHUNK or offset + written > meta["size"]:
                raise HTTPException(400, "Piece too big")
            fh.write(chunk)
    done = PARTS / f"{uid}.done"
    ranges = json.loads(done.read_text()) if done.exists() else []
    ranges.append([offset, offset + written])
    done.write_text(json.dumps(ranges))
    return {"received": written}


def finish_upload(uid, prefix=""):
    meta = part_meta(uid)
    done = PARTS / f"{uid}.done"
    end = 0  # check the pieces cover the whole file with no holes
    for a, b in sorted(json.loads(done.read_text()) if done.exists() else []):
        if a > end:
            break
        end = max(end, b)
    if end < meta["size"]:
        raise HTTPException(400, f"Upload incomplete ({end * 100 // meta['size']}%) - please try again")
    dest, name = inbox_path(meta["name"], prefix)
    os.replace(PARTS / f"{uid}.part", dest)
    for ext in (".json", ".done"):
        (PARTS / f"{uid}{ext}").unlink(missing_ok=True)
    return dest, name


def check_style(style_id):
    if not style_id:
        return None
    j = get(style_id)
    if j.get("kind") != "style":
        raise HTTPException(400, "Unknown style")
    return style_id


@app.post("/api/login")
async def login(request: Request):
    """PIN -> access key. 5 wrong tries per 15 min locks that phone out; 20 from everyone locks the PIN
    entirely for 15 min, so it can't be guessed through the public link."""
    who = request.headers.get("cf-connecting-ip") or request.client.host
    now = time.time()
    for w in list(_pin_fails):
        _pin_fails[w] = [t for t in _pin_fails[w] if now - t < 900]
        if not _pin_fails[w]:
            del _pin_fails[w]
    if len(_pin_fails.get(who, [])) >= 5 or sum(len(v) for v in _pin_fails.values()) >= 20:
        raise HTTPException(429, "Too many wrong PINs - wait 15 minutes and try again.")
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    pin = re.sub(r"\D", "", str(body.get("pin", "")))
    if len(pin) == 6 and secrets.compare_digest(pin, PIN):
        return {"key": KEY}
    _pin_fails.setdefault(who, []).append(now)
    raise HTTPException(401, "Wrong PIN")


# ---------- settings, music, proof screenshots, notifications (all from the phone) ----------

@app.get("/api/settings")
def settings_get():
    return {"settings": prefs.get_settings(), "music": prefs.music_tracks(), "proof": prefs.proof_list(),
            "sizes": list(prefs.CAPTION_SIZES)}


@app.post("/api/settings")
async def settings_set(request: Request):
    body = await request.json()
    prefs.save_settings(body if isinstance(body, dict) else {})
    return settings_get()


@app.post("/api/music")
def music_add(file: UploadFile = File(...)):
    name = re.sub(r"[^\w.-]+", "_", Path(file.filename or "track.mp3").name)[:60]
    if Path(name).suffix.lower() not in (".mp3", ".m4a", ".wav", ".aac", ".ogg"):
        raise HTTPException(400, "Music must be an MP3, M4A, WAV, AAC or OGG file.")
    prefs.MUSIC.mkdir(parents=True, exist_ok=True)
    with open(prefs.MUSIC / name, "wb") as fh:
        shutil.copyfileobj(file.file, fh)
    return settings_get()


@app.delete("/api/music/{name}")
def music_del(name: str):
    p = prefs.MUSIC / Path(name).name
    p.unlink(missing_ok=True)
    if prefs.get_settings().get("music") == p.name:
        prefs.save_settings({"music": None})
    return settings_get()


@app.post("/api/proof")
def proof_add(label: str = Form(...), file: UploadFile = File(...)):
    tmp = prefs.PROOF / "_upload"
    prefs.PROOF.mkdir(parents=True, exist_ok=True)
    with open(tmp, "wb") as fh:
        shutil.copyfileobj(file.file, fh)
    png = prefs.PROOF / "_upload.png"
    p = subprocess.run([worker.ffmpeg(), "-y", "-v", "error", "-i", str(tmp), "-frames:v", "1", "-vf",
                        "scale='min(1400,iw)':-2", str(png)], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    tmp.unlink(missing_ok=True)
    if p.returncode or not png.exists():
        raise HTTPException(400, "Couldn't read that image - try a PNG or JPG screenshot.")
    prefs.add_proof(label.strip() or "Proof", png)
    return settings_get()


@app.get("/api/proof/{pid}/image")
def proof_image(pid: str):
    item = next((i for i in prefs.proof_list() if i["id"] == pid), None)
    if not item:
        raise HTTPException(404)
    return FileResponse(prefs.PROOF / item["file"], media_type="image/png")


@app.delete("/api/proof/{pid}")
def proof_del(pid: str):
    prefs.delete_proof(pid)
    return settings_get()


@app.get("/api/push/key")
def push_key():
    return {"key": prefs.push_public_key()}


@app.post("/api/push/subscribe")
async def push_subscribe(request: Request):
    try:
        n = prefs.add_subscription(await request.json())
    except ValueError:
        raise HTTPException(400, "bad subscription")
    threading.Thread(target=prefs.notify, args=("Notifications are on ✓",
                                                 "You'll get a ping here whenever an edit is ready."),
                     daemon=True).start()
    return {"ok": True, "phones": n}


@app.get("/api/logos")
def list_logos():
    custom = worker.logos.custom_logos()
    return {"custom": [{"name": n, "keywords": c["keywords"]} for n, c in custom.items()],
            "builtin": sorted(worker.logos.KNOWN)}


@app.get("/api/logos/{name}/image")
def logo_image(name: str):
    c = worker.logos.custom_logos().get(name)
    if not c:
        raise HTTPException(404)
    return FileResponse(worker.logos.CUSTOM / c["file"], media_type="image/png")


@app.post("/api/logos")
def add_logo(name: str = Form(...), keywords: str = Form(""), file: UploadFile = File(...)):
    name = re.sub(r"\s+", " ", name).strip()[:40]
    if not name:
        raise HTTPException(400, "Give the logo a name.")
    tmp = worker.logos.CUSTOM / "_upload"
    worker.logos.CUSTOM.mkdir(parents=True, exist_ok=True)
    with open(tmp, "wb") as fh:
        shutil.copyfileobj(file.file, fh)
    png = worker.logos.CUSTOM / "_upload.png"
    # any phone image format -> PNG (keeps transparency), max 800px
    p = subprocess.run([worker.ffmpeg(), "-y", "-v", "error", "-i", str(tmp), "-frames:v", "1", "-vf",
                        "scale='min(800,iw)':-2", str(png)], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    tmp.unlink(missing_ok=True)
    if p.returncode or not png.exists():
        raise HTTPException(400, "Couldn't read that image - try a PNG or JPG.")
    kws = [k.strip() for k in keywords.split(",") if k.strip()]
    worker.logos.add_custom(name, kws, png)
    png.unlink(missing_ok=True)
    return list_logos()


@app.delete("/api/logos/{name}")
def delete_logo(name: str):
    data = worker.logos.custom_logos()
    c = data.pop(name, None)
    if c:
        (worker.logos.CUSTOM / c["file"]).unlink(missing_ok=True)
        (worker.logos.CUSTOM / "custom.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    return list_logos()


@app.get("/api/styles")
def styles():
    return [{"id": s["id"], "name": s["name"]} for s in worker.list_styles()]


@app.post("/api/jobs")
async def upload(file: UploadFile | None = File(None), example: UploadFile | None = File(None),
                 upload_id: str = Form(""), example_upload_id: str = Form(""),
                 example_name: str = Form(""), style_id: str = Form(""), notes: str = Form(""),
                 style: str = Form("auto"), captions: str = Form("1"), logos: str = Form("1")):
    if not (file or example or upload_id or example_upload_id):
        raise HTTPException(400, "Pick a video first.")
    created = []
    sid = check_style(style_id)
    if example or example_upload_id:  # learn the example's edit first; the edit job waits for it (FIFO)
        ex_path, ex_name = finish_upload(example_upload_id, "example_") if example_upload_id \
            else save_upload(example, "example_")
        sj = worker.create_style_job(ex_path, (example_name.strip() or Path(ex_name).stem)[:40])
        sid = sj["id"]
        created.append(public(sj))
    if file or upload_id:
        dest, name = finish_upload(upload_id) if upload_id else save_upload(file)
        job = worker.create_job(dest, name, notes.strip()[:1000], style if style in worker.STYLES else "auto",
                                captions != "0", style_id=sid, logos=logos != "0")
        created.append(public(job))
    return created


@app.post("/api/jobs/{jid}/redo")
def redo(jid: str, notes: str = Form(""), style: str = Form(""), captions: str = Form("1"),
         style_id: str = Form(""), revise: str = Form("0")):
    old = get(jid)
    if old.get("kind") == "style":  # re-analyze the example
        job = worker.create_style_job(Path(old["source"]), old["name"])
    else:
        sid = check_style(style_id) if style_id else (None if style in worker.STYLES else old.get("style_id"))
        extra = {}
        if old.get("revise") and old.get("status") == "error" and revise != "1":
            # "Try again" on a failed fix request: same request, same starting point.
            extra = {"version": old.get("version"), "revise": old["revise"]}
            notes = notes or old.get("notes", "")
        elif revise == "1" and old.get("status") == "done":
            # Chat fix: change only what was asked, starting from the previous version's decisions.
            v = int(old.get("version") or 1) + 1
            extra = {"version": v, "revise": {
                "prev": old.get("result"),
                "history": ((old.get("revise") or {}).get("history") or []) + [notes.strip()[:300]]}}
        job = worker.create_job(Path(old["source"]), old["name"], notes.strip()[:1000],
                                style if style in worker.STYLES else old["style"], captions != "0",
                                redo_of=jid, style_id=sid, logos=old.get("logos", True), **extra)
    return public(job)


@app.delete("/api/jobs/{jid}")
def delete(jid: str):
    j = get(jid)
    if j["status"] == "running":
        raise HTTPException(409, "Still processing - try again when it's done.")
    worker.delete_job(jid)
    return {"ok": True}


@app.get("/api/jobs/{jid}/video")
def video(jid: str, dl: int = 0):
    j = get(jid)
    p = Path(j["source"]) if j.get("kind") == "style" else worker.OUT / f"{jid}.mp4"
    if j["status"] != "done" or not p.exists():
        raise HTTPException(404, "Not ready")
    fname = f"{Path(j['name']).stem}_edit.mp4"
    return FileResponse(p, media_type="video/mp4", filename=fname if dl else None,
                        content_disposition_type="attachment" if dl else "inline")


@app.get("/api/jobs/{jid}/poster")
def poster(jid: str):
    p = worker.OUT / f"{jid}.jpg"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg")


def get(jid):
    if not re.fullmatch(r"[\w-]+", jid) or not worker.job_path(jid).exists():
        raise HTTPException(404, "No such video")
    return worker.load(jid)


def tailscale_url():
    exe = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
    if not os.path.isfile(exe):
        return None
    try:
        out = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        dns = json.loads(out)["Self"]["DNSName"].rstrip(".")
        return f"https://{dns}/?k={KEY}" if dns else None
    except Exception:
        return None


def qr_svg(text):
    import qrcode
    import qrcode.image.svg
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathFillImage, box_size=12, border=2)
    return img.to_string(encoding="unicode")


PROXY_HEADERS = ("x-forwarded-for", "cf-connecting-ip", "cf-ray", "forwarded", "tailscale-user-login",
                 "x-real-ip")


@app.get("/pair", response_class=HTMLResponse)
def pair(request: Request):
    # Only on the laptop itself: shows the secret link as a QR code to scan with the phone.
    # Tunnels (Cloudflare, Tailscale serve) connect from 127.0.0.1 too, so also refuse anything proxied.
    if request.client.host not in ("127.0.0.1", "::1") or any(h in request.headers for h in PROXY_HEADERS):
        raise HTTPException(404)
    links, note = [], ""
    if tunnel.registered():
        links.append(("Permanent link — add this one to your home screen", f"{FRONT_DOOR}/#k={KEY}"))
    if tunnel.url():
        links.append(("Today's direct link (changes on restart)", f"{tunnel.url()}/?k={KEY}"))
    else:
        st = tunnel.status()
        note = ("<p class=warn>Public link not set up yet: cloudflared isn't installed. See PHONE-SETUP.md.</p>"
                if st == "missing" else
                f"<p class=warn>Public link is {html.escape(st)}… this page refreshes itself.</p>"
                "<script>setTimeout(()=>location.reload(),3000)</script>")
    ts = tailscale_url()
    if ts:
        links.append(("Anywhere (Tailscale)", ts))
    links.append(("Same Wi-Fi only (not eduroam)", f"http://{lan_ip()}:{PORT}/?k={KEY}"))
    blocks = "".join(
        f"<section><h2>{html.escape(t)}</h2><div class=qr>{qr_svg(u)}</div><code>{html.escape(u)}</code></section>"
        for t, u in links)
    blocks = (f"<p style='font-size:22px'>Your PIN: <b style='letter-spacing:4px'>{PIN}</b> "
              f"<span style='color:#9a9aa6;font-size:15px'>(type it once on a new phone)</span></p>"
              + note + "<div class=grid>" + blocks + "</div>")
    return f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Pair your phone</title><style>
body{{margin:0;background:#0e0e11;color:#f4f4f6;font:16px/1.5 system-ui,sans-serif;padding:24px 16px}}
main{{max-width:900px;margin:auto}} h1{{margin:0 0 4px}} p{{color:#9a9aa6}}
.grid{{display:flex;flex-wrap:wrap;gap:20px}} section{{background:#18181d;border:1px solid #2a2a31;border-radius:16px;padding:16px;flex:1;min-width:260px}}
h2{{font-size:16px;margin:0 0 12px}} .qr{{background:#fff;border-radius:12px;padding:8px;max-width:300px}} .qr svg{{width:100%;height:auto;display:block}}
code{{display:block;margin-top:10px;font-size:12px;word-break:break-all;color:#9a9aa6}}
.warn{{color:#ffd23f}}</style>
<main><h1>Pair your phone</h1><p>Point your phone camera at a code, open the link, then add it to your Home Screen.</p>
{blocks}</main>"""


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def banner():
    url = f"http://{lan_ip()}:{PORT}/?k={KEY}"
    print("\n  UGC Editor phone app is running.")
    print(f"  Same Wi-Fi link: {url}")
    print(f"  QR codes to scan: http://localhost:{PORT}/pair   (setup help: PHONE-SETUP.md)\n")
    try:
        import qrcode
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.print_ascii(invert=True)
        print("  Scan this with your phone camera.\n")
    except Exception:
        pass


if __name__ == "__main__":
    import atexit
    worker.start()
    banner()
    if tunnel.start(PORT):
        atexit.register(tunnel.stop)
        print("  Starting the public link (any network)…")
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
