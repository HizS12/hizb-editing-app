"""Shared helpers: locating ffmpeg, probing media, work-dir layout."""
import glob
import json
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "work"


def find_bin(name: str) -> str:
    """Find ffmpeg/ffprobe: bundled tools/bin first, then PATH, then winget's install location."""
    bundled = ROOT / "tools" / "bin" / f"{name}.exe"
    if bundled.is_file():
        return str(bundled)
    hit = shutil.which(name)
    if hit:
        return hit
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [os.path.join(local, "Microsoft", "WinGet", "Links", f"{name}.exe")]
    candidates += glob.glob(
        os.path.join(local, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "*", "bin", f"{name}.exe")
    )
    for c in candidates:
        if os.path.isfile(c):
            return c
    raise SystemExit(f"{name} not found. Install it with: winget install Gyan.FFmpeg")


FFMPEG = None
FFPROBE = None


def ffmpeg() -> str:
    global FFMPEG
    FFMPEG = FFMPEG or find_bin("ffmpeg")
    return FFMPEG


def ffprobe() -> str:
    global FFPROBE
    FFPROBE = FFPROBE or find_bin("ffprobe")
    return FFPROBE


def run(cmd, cwd=None):
    print("$", " ".join(str(c) for c in cmd[:6]), "..." if len(cmd) > 6 else "")
    subprocess.run([str(c) for c in cmd], check=True, cwd=cwd)


def probe(path) -> dict:
    out = subprocess.run(
        [ffprobe(), "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    info = json.loads(out)
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    res = {"duration": float(info["format"]["duration"]), "has_audio": a is not None}
    if v:
        w, h = int(v["width"]), int(v["height"])
        rot = 0
        for sd in v.get("side_data_list", []):
            rot = int(sd.get("rotation", rot) or 0)
        rot = int(v.get("tags", {}).get("rotate", rot) or 0)
        if abs(rot) in (90, 270):  # phone footage often stores portrait as rotated landscape
            w, h = h, w
        def rate(s):
            num, _, den = (s or "0/1").partition("/")
            return float(num) / float(den or 1) if float(den or 1) else 0.0

        nominal, avg = rate(v.get("r_frame_rate")), rate(v.get("avg_frame_rate"))
        # Phones record variable frame rate (an iPhone clip can flip between 30 and 60 fps mid-take),
        # so the "average" can be a nonsense number like 36.9. Always render at a standard rate:
        # the nearest standard to the nominal rate, or 30 when the footage is variable.
        vfr = bool(nominal and avg and abs(avg - nominal) / nominal > 0.02)
        std = [23.976, 24, 25, 29.97, 30, 50, 59.94, 60]
        fps = min(std, key=lambda s: abs(s - (nominal or avg or 30)))
        if vfr and fps > 30:
            fps = 30
        # iPhone/Android HDR (HLG or PQ) looks washed out unless tone-mapped to SDR.
        hdr = v.get("color_transfer") in ("arib-std-b67", "smpte2084")
        res.update(width=w, height=h, fps=fps, vfr=vfr, hdr=hdr)
    return res


def workdir_for(video) -> Path:
    d = WORK / Path(video).stem
    d.mkdir(parents=True, exist_ok=True)
    return d


_NVENC = {}


def has_nvenc(exe=None) -> bool:
    exe = exe or ffmpeg()
    if exe in _NVENC:
        return _NVENC[exe]
    out = subprocess.run([exe, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    ok = False
    if "h264_nvenc" in out:
        # Encoder can be listed but unusable (driver too old for this build); try a real encode.
        test = subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i", "color=black:s=256x256:d=0.1",
                               "-c:v", "h264_nvenc", "-f", "null", "-"], capture_output=True)
        ok = test.returncode == 0
    _NVENC[exe] = ok
    return ok


def render_ffmpeg():
    """ffmpeg for the final render: the GPU build (tools/bin/gpu, ffmpeg 7.1 - its NVENC works with
    older NVIDIA drivers) when the graphics card can encode, else the normal one."""
    gpu = ROOT / "tools" / "bin" / "gpu" / "ffmpeg.exe"
    if gpu.is_file() and has_nvenc(str(gpu)):
        return str(gpu), True
    return ffmpeg(), has_nvenc()
