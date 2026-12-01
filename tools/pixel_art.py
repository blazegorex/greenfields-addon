"""The pixel-art look: builds the game's textures from the PixelLab art kept in tools/art/pixel/ and
writes Greenfields/Data/ArtFx.lua, the one-shot bursts UI/Motion.lua plays for a win or a yes.

    python -P tools/pixel_art.py

What's in tools/art/pixel/ (all PNG, made with PixelLab from the procedural art in Nov 2026; the
subscription's gone, so this folder is the source now, not something to regenerate):
    banners/<page>.png       800 x 112, the whole banner, both halves joined
    portraits/<stat>.png     Hall of Fame title icons, border already cut off
    crest.png, minimap.png
    vfx/<kind>.png           one-shot bursts (PixelLab's VFX), laid out as bursts.json says

Each banner's light is measured too (spill, below) and written to ArtFx.lua: no art of its own, so
it can't go missing, just colours for the pools of light the game draws under the banner.

Run this after tools/make_scenes.py: that one paints the old poster banners over these.
"""
import json
import math
import os
import sys

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import make_media  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "tools", "art", "pixel")
MEDIA = os.path.join(ROOT, "Greenfields", "Media")
ART_FX = os.path.join(ROOT, "Greenfields", "Data", "ArtFx.lua")
GAME = "Interface\\\\AddOns\\\\Greenfields\\\\Media\\\\art\\\\"


def save(img, name):
    old = make_media.OUT
    make_media.OUT = MEDIA
    try:
        make_media.save_tga(img, name)
    finally:
        make_media.OUT = old


def pow2(n):
    return 1 << max(4, math.ceil(math.log2(n)))


def crisp(im, size):
    """Pixel art at a size that isn't a whole multiple of the source. Nearest-neighbour makes some
    pixels a texel fatter than their neighbours, which reads as lumpy lettering and wobbly edges.
    This gives every source pixel the same share: blown up by a whole number first, then averaged
    down. Alpha is premultiplied so edges don't pick up a dark fringe."""
    k = max(2, math.ceil(max(size[0] / im.width, size[1] / im.height))) * 2
    big = im.convert("RGBa").resize((im.width * k, im.height * k), Image.NEAREST)
    return big.resize(size, Image.BOX).convert("RGBA")


POOLS = 7


def spill(im):
    """The light a banner's scene throws down the page: POOLS colours across its width, each the
    colour of the lit things in that stretch of its lower half, and how strong (0 to 1). The game
    draws them as soft pools of light under the banner, added over the night (UI/MainFrame.lua)."""
    a = np.asarray(im.convert("RGB"), np.float32) / 255.0
    band = a[a.shape[0] * 45 // 100:]
    lum = band.max(axis=2)
    sat = lum - band.min(axis=2)
    w = (lum ** 2) * (0.35 + sat) + 1e-4
    col = (band * w[..., None]).sum(axis=0) / w.sum(axis=0)[:, None]
    amb = band.reshape(-1, 3).mean(axis=0)
    col = col * 0.7 + amb * 0.3
    # how much each column has to give: its lit pixels, not its dark ones
    power = (w.sum(axis=0) / band.shape[0]) ** 0.5
    n = col.shape[0]
    sigma = n * 0.075
    xs = np.arange(-int(sigma * 3), int(sigma * 3) + 1, dtype=np.float32)
    kern = np.exp(-(xs / sigma) ** 2 / 2)
    kern /= kern.sum()
    pad = len(xs) // 2

    def smear(v):
        return np.convolve(np.pad(v, pad, mode="edge"), kern, mode="valid")

    col = np.stack([smear(col[:, i]) for i in range(3)], axis=1)
    power = smear(power)
    power = 0.55 + 0.45 * power / max(1e-6, power.max())
    # push the colour: a wash this faint needs the hue to carry it
    grey = col.mean(axis=1, keepdims=True)
    col = np.clip(grey + (col - grey) * 1.55, 0, None)
    col = col / np.maximum(1e-6, col.max(axis=1, keepdims=True))
    out = []
    for k in range(POOLS):
        x = int((k + 0.5) / POOLS * n)
        out.append((round(float(col[x, 0]), 3), round(float(col[x, 1]), 3), round(float(col[x, 2]), 3), round(float(power[x]), 3)))
    return out


def lua_row(d):
    parts = []
    for k in ("tex", "cols", "frames", "cw", "ch", "fps"):
        v = d[k]
        parts.append('%s = %s' % (k, ('"%s"' % v) if isinstance(v, str) else repr(v)))
    return "{ " + ", ".join(parts) + " }"


def main():
    # banners
    spills = {}
    for f in sorted(os.listdir(os.path.join(SRC, "banners"))):
        name = f[:-4]
        im = Image.open(os.path.join(SRC, "banners", f)).convert("RGBA")
        save(crisp(im, (2048, 256)), os.path.join("art", "hero_" + name))
        spills[name] = spill(im)
    # portraits, crest and the minimap button
    for f in sorted(os.listdir(os.path.join(SRC, "portraits"))):
        im = Image.open(os.path.join(SRC, "portraits", f)).convert("RGBA")
        save(crisp(im, (128, 128)), os.path.join("art", "title_" + f[:-4]))
    save(crisp(Image.open(os.path.join(SRC, "crest.png")).convert("RGBA"), (128, 128)), os.path.join("art", "crest"))
    save(Image.open(os.path.join(SRC, "minimap.png")).convert("RGBA").resize((64, 64), Image.NEAREST), "minimap")

    # the one-shot bursts: their sheets padded out to a power of two
    bursts = {}
    for kind, b in sorted(json.load(open(os.path.join(SRC, "vfx", "bursts.json"), encoding="utf-8")).items()):
        im = Image.open(os.path.join(SRC, "vfx", b["file"])).convert("RGBA")
        tw, th = pow2(im.width), pow2(im.height)
        sheet = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        sheet.paste(im, (0, 0))
        save(sheet, os.path.join("art", "burst_" + kind))
        bursts[kind] = {"tex": GAME + "burst_" + kind, "cols": b["cols"], "frames": b["frames"], "fps": b["fps"],
                        "cw": round(b["cell"] / tw, 6), "ch": round(b["cell"] / th, 6)}

    lua = """--[[ Greenfields - Data/ArtFx.lua
     GENERATED by tools/pixel_art.py - the one-shot bursts UI:Burst plays. Each is a flipbook
     sheet of `frames` cells, `cols` across, each cw x ch of the texture.

     spills[page] is the light that page's banner throws down the window: colours left to right,
     each { r, g, b, strength }. UI/MainFrame.lua draws them as pools of light under the banner. ]]

local _, GF = ...

GF.ArtFx = {
    bursts = {
%s
    },
    spills = {
%s
    },
}
""" % ("\n".join("        %s = %s," % (k, lua_row(v)) for k, v in sorted(bursts.items())),
       "\n".join("        %s = { %s }," % (k, ", ".join("{ %g, %g, %g, %g }" % c for c in v)) for k, v in sorted(spills.items())))
    open(ART_FX, "w", encoding="utf-8", newline="\n").write(lua)
    print("banners, portraits, crest, minimap, %d bursts and %d spills" % (len(bursts), len(spills)))


if __name__ == "__main__":
    main()
