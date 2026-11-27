"""Brand logo badges that pop up when the creator says a brand name ("open up TikTok" -> TikTok logo).

Sources, in order:
1. assets/logos/custom/   - logos the user added themselves (phone app or by hand); custom.json maps
                            name -> {"file": "...png", "keywords": [...]}
2. Simple Icons (CC0)     - big platforms (TikTok, Shopify, AliExpress, Claude, ChatGPT...) in brand colour
3. the brand's own site   - its published app icon (e.g. dropmagic.ai/icon-512.png) for anything else

Everything is rendered to a rounded white badge PNG and cached in assets/logos/.

    python tools/logos.py tiktok shopify dropmagic.ai     # pre-fetch / test
"""
import base64
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "assets" / "logos"
CUSTOM = DIR / "custom"
SI = "https://cdn.jsdelivr.net/npm/simple-icons@15.10.0"
UA = {"User-Agent": "Mozilla/5.0 (UGC video agent logo fetcher)"}
BADGE = 512

# Brands people mention in UGC / e-com videos -> Simple Icons slug + the words that trigger them.
KNOWN = {
    "TikTok": ("tiktok", ["tiktok", "tiktoks", "tik tok", "tiktok shop"]),
    "AliExpress": ("aliexpress", ["aliexpress", "ali express"]),
    "Alibaba": ("alibabadotcom", ["alibaba"]),
    "Shopify": ("shopify", ["shopify", "chopify"]),
    "Claude": ("claude", ["claude", "claud"]),
    "ChatGPT": ("openai", ["chatgpt", "chat gpt", "gpt", "openai"]),
    "Instagram": ("instagram", ["instagram", "insta", "reels"]),
    "YouTube": ("youtube", ["youtube", "shorts"]),
    "Facebook": ("facebook", ["facebook"]),
    "Stripe": ("stripe", ["stripe"]),
    "PayPal": ("paypal", ["paypal"]),
    "Google": ("google", ["google"]),
    "Etsy": ("etsy", ["etsy"]),
    "eBay": ("ebay", ["ebay"]),
    "Canva": ("canva", ["canva"]),
    "CapCut": ("capcut", ["capcut", "cap cut"]),
    "Snapchat": ("snapchat", ["snapchat"]),
    "Pinterest": ("pinterest", ["pinterest"]),
    "WooCommerce": ("woocommerce", ["woocommerce"]),
    "Klaviyo": ("klaviyo", ["klaviyo"]),
}


def slugify(name):
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def norm(w):
    return re.sub(r"[^a-z0-9.]", "", w.lower()).rstrip(".")


def _get(url, timeout=20):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read(), r.headers.get("Content-Type", "")


def _render(svg: str, out: Path):
    import resvg_py
    png = resvg_py.svg_to_bytes(svg_string=svg)
    out.write_bytes(bytes(png))
    return out


def _badge_svg(inner):
    pad = 70
    return (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
            f'width="{BADGE}" height="{BADGE}" viewBox="0 0 {BADGE} {BADGE}">'
            f'<defs><clipPath id="r"><rect width="{BADGE}" height="{BADGE}" rx="110"/></clipPath></defs>'
            f'<rect width="{BADGE}" height="{BADGE}" rx="110" fill="#ffffff"/>'
            f'<g clip-path="url(#r)">{inner(pad)}</g></svg>')


def simple_icon(name, slug):
    out = DIR / f"{slugify(name)}.png"
    if out.exists():
        return out
    svg = _get(f"{SI}/icons/{slug}.svg")[0].decode("utf-8")
    path = re.search(r'<path d="([^"]+)"', svg).group(1)
    data = _meta().get(slug, {})
    color = {"openai": "#000000"}.get(slug, "#" + data.get("hex", "000000"))  # ChatGPT's mark is shown black
    if color.lower() in ("#ffffff", "#fffc00"):  # white/very light brand colours vanish on a white badge
        color = "#111111"
    size = BADGE - 2 * 70
    DIR.mkdir(parents=True, exist_ok=True)
    return _render(_badge_svg(lambda pad: f'<g transform="translate({pad},{pad}) scale({size / 24})">'
                                          f'<path d="{path}" fill="{color}"/></g>'), out)


_META = {}


def _meta():
    if not _META:
        cache = DIR / "simple-icons.json"
        if not cache.exists():
            DIR.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(_get(f"{SI}/data/simple-icons.json", timeout=60)[0])
        raw = json.loads(cache.read_text(encoding="utf-8"))
        for ic in raw if isinstance(raw, list) else raw.get("icons", []):
            s = ic.get("slug") or slugify(ic.get("title", ""))
            _META[s] = ic
    return _META


def site_icon(name, domain):
    """The brand's own published icon (apple-touch-icon / 512px icon / og:image), as a badge."""
    out = DIR / f"{slugify(name)}.png"
    if out.exists():
        return out
    base = "https://" + domain.strip().strip("/").removeprefix("https://").removeprefix("http://")
    html = _get(base, timeout=20)[0].decode("utf-8", "replace")
    cands = []
    for m in re.finditer(r"<link[^>]+>", html, re.I):
        tag = m.group(0)
        if not re.search(r'rel="?[^">]*icon', tag, re.I):
            continue
        href = re.search(r'href="([^"]+)"', tag)
        size = re.search(r'sizes="(\d+)x', tag)
        if href:
            cands.append((int(size.group(1)) if size else (180 if "apple" in tag else 32), href.group(1)))
    og = re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html, re.I)
    cands.sort(reverse=True)
    for size, href in cands:
        if size < 120 or href.endswith(".ico"):
            continue
        img, ctype = _get(urllib.parse.urljoin(base + "/", href))
        mime = "image/svg+xml" if href.endswith(".svg") or "svg" in ctype else "image/png"
        b64 = base64.b64encode(img).decode()
        DIR.mkdir(parents=True, exist_ok=True)
        return _render(_badge_svg(lambda pad: f'<image x="{pad}" y="{pad}" width="{BADGE - 2 * pad}" '
                                              f'height="{BADGE - 2 * pad}" preserveAspectRatio="xMidYMid meet" '
                                              f'xlink:href="data:{mime};base64,{b64}"/>'), out)
    if og:
        raise RuntimeError(f"{domain}: only a social preview image, no proper logo icon")
    raise RuntimeError(f"{domain}: no logo icon found")


def custom_logos():
    f = CUSTOM / "custom.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def add_custom(name, keywords, png_path):
    """Register a user-supplied logo (already a PNG) - rendered as the same white badge."""
    CUSTOM.mkdir(parents=True, exist_ok=True)
    b64 = base64.b64encode(Path(png_path).read_bytes()).decode()
    out = _render(_badge_svg(lambda pad: f'<image x="{pad}" y="{pad}" width="{BADGE - 2 * pad}" '
                                         f'height="{BADGE - 2 * pad}" preserveAspectRatio="xMidYMid meet" '
                                         f'xlink:href="data:image/png;base64,{b64}"/>'), CUSTOM / f"{slugify(name)}.png")
    data = custom_logos()
    data[name] = {"file": out.name, "keywords": sorted({norm(k) for k in keywords + [name] if norm(k)})}
    (CUSTOM / "custom.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    return out


def catalog(extra=None):
    """name -> keywords. extra: [{"name", "domain", "keywords"}] brands Claude spotted in the script."""
    cat = {name: [norm(k) for k in kws] for name, (_, kws) in KNOWN.items()}
    for b in extra or []:
        if b.get("name") and b["name"] not in cat:
            kws = [b["name"], b.get("domain", "")] + list(b.get("keywords") or [])
            cat[b["name"]] = sorted({norm(k) for k in kws if norm(k)})
    for name, c in custom_logos().items():
        cat[name] = c["keywords"]
    return cat


def logo_for(name, extra=None):
    """PNG badge for a brand, or None if we can't get a decent one."""
    c = custom_logos().get(name)
    if c:
        return CUSTOM / c["file"]
    try:
        if name in KNOWN:
            return simple_icon(name, KNOWN[name][0])
        b = next((b for b in extra or [] if b.get("name") == name), None)
        if b and b.get("domain"):
            return site_icon(name, b["domain"])
    except Exception as e:
        print(f"logo for {name} unavailable: {e}")
    return None


def find_mentions(words, cat):
    """[(name, word_index, n_words)] for every brand mention, matching 1-3 word phrases."""
    toks = [norm(w["w"]) for w in words]
    keys = {}
    for name, kws in cat.items():
        for k in kws:
            parts = [p for p in re.split(r"\s+", k) if p]
            if parts:
                keys.setdefault(tuple(parts), name)
                keys.setdefault(("".join(parts),), name)
    out, i = [], 0
    while i < len(toks):
        for n in (3, 2, 1):
            seq = tuple(toks[i:i + n])
            if len(seq) == n and seq in keys:
                out.append((keys[seq], words[i]["i"], n))
                i += n - 1
                break
            joined = ("".join(toks[i:i + n]),)
            if n > 1 and len(toks[i:i + n]) == n and joined in keys:
                out.append((keys[joined], words[i]["i"], n))
                i += n - 1
                break
        i += 1
    return out


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        if "." in arg:
            print(site_icon(arg.split(".")[0].title(), arg))
        else:
            name = next((n for n, (s, _) in KNOWN.items() if s == arg or slugify(n) == arg), arg)
            print(logo_for(name))
