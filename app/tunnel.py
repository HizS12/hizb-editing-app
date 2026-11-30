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


def _public_ok(u):
    """Is the link reachable the way a phone would reach it? Look the hostname up through public DNS
    (DNS-over-HTTPS, so this laptop's own network/DNS can't fool us) and request it through that IP."""
    import json
    import urllib.request
    host = u.removeprefix("https://")
    answers = None
    for doh in (f"https://dns.google/resolve?name={host}&type=A",
                f"https://cloudflare-dns.com/dns-query?name={host}&type=A"):
        try:
            req = urllib.request.Request(doh, headers={"accept": "application/dns-json", "User-Agent": "ugc-editor"})
            with urllib.request.urlopen(req, timeout=10) as r:
                answers = [a["data"] for a in json.loads(r.read()).get("Answer", []) if a.get("type") == 1]
            break
        except Exception:
            continue
    if answers is None:
        return None  # can't tell (our own internet is down) - don't count it either way
    if not answers:
        return False  # the link no longer exists
    curl = shutil.which("curl") or shutil.which("curl.exe")
    if not curl:
        return True
    p = subprocess.run([curl, "-s", "-o", os.devnull, "-w", "%{http_code}", "--max-time", "15",
                        "--resolve", f"{host}:443:{answers[0]}", f"{u}/api/styles"],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    return p.stdout.strip() in ("200", "401")  # 401 = reached the app, just no key


def _watchdog(port):
    """cloudflared can stay alive while its link is dead (after the laptop sleeps or changes network,
    Cloudflare drops the quick tunnel - the process even keeps reporting 'ready'). So besides its
    /ready endpoint, check the link from the outside every minute; 3 failures in a row -> restart it.
    The restart gets a new link, which is reported to the Vercel app automatically."""
    import urllib.request
    bad = 0
    while True:
        time.sleep(60)
        p, u = _state.get("proc"), _state.get("url")
        if not p or p.poll() is not None or not u or time.time() - _state.get("since", 0) < 90:
            continue
        try:
            with urllib.request.urlopen(f"http://{METRICS.format(port=port + 1)}/ready", timeout=5) as r:
                ok = r.status == 200
        except Exception:
            ok = False
        if ok:
            ok = _public_ok(u)
            if ok is None:
                continue
        bad = 0 if ok else bad + 1
        if bad >= 3:
            print("  Public link went dead (laptop slept or changed network?) - getting a new one…")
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
                    _state["url"], _state["error"], _state["since"] = m.group(0), None, time.time()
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
