"""Render an on-screen text overlay to a transparent PNG - used for text with emoji, which the
caption engine (libass) can only draw as black-and-white outlines.

Text runs use the overlay's font; emoji use Windows' colour emoji font (Segoe UI Emoji).
"""
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
FONTS = ROOT / "assets" / "fonts"
WIN = Path(r"C:\Windows\Fonts")
FONT_FILES = {
    "Poppins Black": FONTS / "Poppins-Black.ttf", "Poppins ExtraBold": FONTS / "Poppins-ExtraBold.ttf",
    "Poppins": FONTS / "Poppins-Bold.ttf", "Anton": FONTS / "Anton-Regular.ttf",
    "Bebas Neue": FONTS / "BebasNeue-Regular.ttf", "Archivo Black": FONTS / "ArchivoBlack-Regular.ttf",
    "Luckiest Guy": FONTS / "LuckiestGuy-Regular.ttf", "Impact": WIN / "impact.ttf",
    "Arial Black": WIN / "ariblk.ttf", "Arial": WIN / "arialbd.ttf", "Segoe UI Black": WIN / "seguibl.ttf",
    "Bahnschrift": WIN / "bahnschrift.ttf", "Comic Sans MS": WIN / "comicbd.ttf",
}
EMOJI_FONT = WIN / "seguiemj.ttf"
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2190-\u21FF\u2300-\u23FF]"
                      "[\uFE0F\u200D\U0001F3FB-\U0001F3FF]*")


def has_emoji(text):
    return bool(EMOJI_RE.search(text or ""))


def rgba(hex_color, default):
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(hex_color or ""))
    return tuple(int(m.group(1)[i:i + 2], 16) for i in (0, 2, 4)) + (255,) if m else default


def runs(text):
    """Split into [(is_emoji, chunk)]."""
    out, pos = [], 0
    for m in EMOJI_RE.finditer(text):
        if m.start() > pos:
            out.append((False, text[pos:m.start()]))
        out.append((True, m.group(0).replace("\uFE0F", "")))
        pos = m.end()
    if pos < len(text):
        out.append((False, text[pos:]))
    return out


def render(ov, W, out: Path, max_width_frac=0.9):
    """ov: overlay dict (text, font, size, color, bg, style). Returns (path, width, height)."""
    text = re.sub(r"\s+", " ", str(ov.get("text", ""))).strip()
    size = max(12, int(W * float(ov.get("size", 0.06)) * 0.82))  # ASS size ~ line height; PIL size ~ em
    boxed = ov.get("style", "box") == "box"
    fg = rgba(ov.get("color"), (0, 0, 0, 255) if boxed else (255, 255, 255, 255))
    bg = rgba(ov.get("bg"), (255, 255, 255, 255) if boxed else (0, 0, 0, 255))
    font_file = FONT_FILES.get(ov.get("font"), WIN / "ariblk.ttf")

    def measure(sz):
        tf = ImageFont.truetype(str(font_file), sz)
        ef = ImageFont.truetype(str(EMOJI_FONT), sz)
        w = sum((ef if e else tf).getlength(chunk) for e, chunk in runs(text))
        return tf, ef, int(w)

    # One line, like the example: shrink (to 60% at most) before giving up and letting it run long.
    tf, ef, tw = measure(size)
    while tw > W * max_width_frac and size > 12 and size > int(W * float(ov.get("size", 0.06)) * 0.82 * 0.6):
        size = int(size * 0.94)
        tf, ef, tw = measure(size)

    pad_x, pad_y = (int(size * 0.45), int(size * 0.28)) if boxed else (int(size * 0.2), int(size * 0.2))
    asc, desc = tf.getmetrics()
    h = asc + desc + 2 * pad_y
    w = tw + 2 * pad_x
    img = Image.new("RGBA", (w + 16, h + 16), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    ox, oy = 8, 8
    if boxed:
        d.rounded_rectangle((ox, oy, ox + w, oy + h), radius=int(size * 0.18), fill=bg)
    else:  # soft drop shadow, like most creator text
        sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh)
        x = ox + pad_x
        for e, chunk in runs(text):
            f = ef if e else tf
            if not e:
                sd.text((x + 3, oy + pad_y + 3), chunk, font=f, fill=(0, 0, 0, 170))
            x += f.getlength(chunk)
        img = Image.alpha_composite(img, sh.filter(ImageFilter.GaussianBlur(3)))
        d = ImageDraw.Draw(img)
    x = ox + pad_x
    for e, chunk in runs(text):
        f = ef if e else tf
        y = oy + pad_y + (asc - f.getmetrics()[0] if e else 0)
        if e:
            d.text((x, y), chunk, font=f, embedded_color=True)
        else:
            stroke = 0 if boxed else max(1, size // 22)
            d.text((x, y), chunk, font=f, fill=fg, stroke_width=stroke, stroke_fill=(0, 0, 0, 200))
        x += f.getlength(chunk)
    img.save(out)
    return out, img.width, img.height
