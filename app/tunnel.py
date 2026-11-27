"""Public HTTPS link via a Cloudflare quick tunnel, so the phone works on any network
(eduroam, mobile data, ...) without installing anything on it.

Needs cloudflared.exe (tools/bin/, PATH, or the MSI install folder). Quick tunnels need no
Cloudflare account, but the https://<random>.trycloudflare.com address changes every time the
app starts, so the phone has to scan the new QR code after a restart.
"""
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

_state = {"url": None, "error": None, "proc": None}


def find_exe():
    downloads = Path.home() / "Downloads"
    for c in (ROOT / "tools" / "bin" / "cloudflared.exe", shutil.which("cloudflared"),
              r"C:\Program Files (x86)\cloudflared\cloudflared.exe", r"C:\Program Files\cloudflared\cloudflared.exe",
              downloads / "cloudflared-windows-amd64.exe", downloads / "cloudflared.exe"):
        if c and os.path.isfile(c):
            return str(c)
    return None


def url():
    return _state["url"]


# ---- report the current link to the permanent Vercel app (hizb-editing-app.vercel.app) ----
FRONT_DOOR = os.environ.get("UGC_FRONT_DOOR", "https://hizb-editing-app.vercel.app")
SECRET_FILE = ROOT / "app" / "register_secret.txt"
_reg = {"url": None, "at": 0.0}


def registered():
    return bool(_reg["url"]) and _reg["url"] == _state["url"]


def _register_loop():
    """Tell Vercel where the laptop is: right after the link changes, and every 10 min anyway."""
    import json
    import urllib.request
    if not SECRET_FILE.exists():
        return
    secret = SECRET_FILE.read_text(encoding="utf-8").strip()
    while True:
        u = _state["url"]
        if u and (u != _reg["url"] or time.time() - _reg["at"] > 600):
            try:
                req = urllib.request.Request(f"{FRONT_DOOR}/api/backend", method="POST",
                                             data=json.dumps({"url": u}).encode(),
                                             headers={"Content-Type": "application/json", "x-register-secret": secret,
                                                      "User-Agent": "ugc-editor-laptop"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    if r.status == 200:
                        if u != _reg["url"]:
                            print(f"  Permanent link now points at this laptop: {FRONT_DOOR}")
                        _reg["url"], _reg["at"] = u, time.time()
            except Exception as e:
                print(f"  couldn't update the permanent link yet ({e}); retrying")
                time.sleep(10)
                continue
        time.sleep(5)


def status():
    if _state["url"]:
        return "up"
    if not find_exe():
        return "missing"
    return "error: " + _state["error"] if _state["error"] else "starting"


METRICS = "127.0.0.1:{port}"


def _watchdog(port):
    """cloudflared can stay alive after the laptop sleeps while its link is dead (Cloudflare drops
    quick tunnels that go offline). Poll its /ready endpoint and restart it after ~90 s of not-ready;
    the restart gets a new link, shown on the pairing page."""
    import urllib.request
    bad = 0
    while True:
        time.sleep(30)
        p = _state.get("proc")
        if not p or p.poll() is not None:
            continue
        try:
            with urllib.request.urlopen(f"http://{METRICS.format(port=port + 1)}/ready", timeout=5) as r:
                ok = r.status == 200
        except Exception:
            ok = False
        bad = 0 if ok else bad + 1
        if bad >= 3:
            print("  Public link went down (laptop slept?) - restarting it…")
            _state["url"], bad = None, 0
            p.terminate()


def _run(exe, port):
    backoff = 5
    threading.Thread(target=_watchdog, args=(port,), daemon=True).start()
    threading.Thread(target=_register_loop, daemon=True).start()
    while True:
        _state["url"] = None
        try:
            p = subprocess.Popen([exe, "tunnel", "--no-autoupdate", "--metrics", METRICS.format(port=port + 1),
                                  "--url", f"http://127.0.0.1:{port}"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                 encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
            _state["proc"] = p
            for line in p.stderr:
                m = URL_RE.search(line)
                if m and not _state["url"]:
                    _state["url"], _state["error"] = m.group(0), None
                    print(f"\n  Public link (any network): {m.group(0)}\n  Scan it from http://localhost:{port}/pair\n")
                    backoff = 5
            p.wait()
            _state["error"] = f"cloudflared exited ({p.returncode}), restarting"
        except Exception as e:
            _state["error"] = str(e)
        time.sleep(backoff)
        backoff = min(backoff * 2, 120)


def start(port):
    exe = find_exe()
    if not exe or os.environ.get("UGC_TUNNEL") == "0":
        return False
    threading.Thread(target=_run, args=(exe, port), daemon=True).start()
    return True


def stop():
    p = _state.get("proc")
    if p and p.poll() is None:
        p.terminate()
