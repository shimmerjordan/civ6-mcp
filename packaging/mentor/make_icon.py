"""Draw the control panel icon (a gold microphone in a gold ring) as a multi-size .ico.

    uv run --extra mentor python packaging/mentor/make_icon.py

Writes src/civ_mcp/mentor/gui/static/icon.ico (used for the window and CivMentor.exe).
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "src" / "civ_mcp" / "mentor" / "gui" / "static" / "icon.ico"
BIG = 1024
U = BIG / 48  # the design is on a 48-unit grid (same as the emblem in index.html)
SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]


def gold_fill(mask: Image.Image) -> Image.Image:
    top, bottom = (241, 209, 137), (184, 137, 47)
    gradient = Image.new("RGBA", (1, BIG))
    for y in range(BIG):
        t = y / (BIG - 1)
        gradient.putpixel(
            (0, y), tuple(round(a + (b - a) * t) for a, b in zip(top, bottom)) + (255,)
        )
    gradient = gradient.resize((BIG, BIG))
    layer = Image.new("RGBA", (BIG, BIG), (0, 0, 0, 0))
    layer.paste(gradient, (0, 0), mask)
    return layer


def draw() -> Image.Image:
    img = Image.new("RGBA", (BIG, BIG), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    r = 22.5 * U
    c = 24 * U
    d.ellipse((c - r, c - r, c + r, c + r), fill=(23, 32, 43, 255))

    mask = Image.new("L", (BIG, BIG), 0)
    m = ImageDraw.Draw(mask)
    ring = 2.6 * U
    m.ellipse((c - r, c - r, c + r, c + r), fill=255)
    m.ellipse((c - r + ring, c - r + ring, c + r - ring, c + r - ring), fill=0)
    # microphone capsule
    m.rounded_rectangle(
        (18.6 * U, 10.5 * U, 29.4 * U, 29.5 * U), radius=5.4 * U, fill=255
    )
    # holder arc, stem and base
    w = round(2.6 * U)
    m.arc((14.8 * U, 14.8 * U, 33.2 * U, 33.2 * U), start=0, end=180, fill=255, width=w)
    m.line((24 * U, 33 * U, 24 * U, 37.5 * U), fill=255, width=w)
    m.rounded_rectangle(
        (18.4 * U, 36.2 * U, 29.6 * U, 38.8 * U), radius=1.3 * U, fill=255
    )
    img.alpha_composite(gold_fill(mask))
    return img


def main() -> None:
    big = draw()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    big.resize((256, 256), Image.LANCZOS).save(OUT, sizes=[(s, s) for s in SIZES])
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
