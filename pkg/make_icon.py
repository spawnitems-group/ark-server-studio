"""make_icon.py - build-time helper: PNG -> multi-resolution Windows .ico (Pillow).

The official app icon is the SpawnItems logo, already shipped as `assets/app.ico`
(= `assets/brand/spawnitems.ico`). The build uses that file directly; this helper is
only needed if the .ico is missing or the logo artwork changes:

    python pkg/make_icon.py --src assets/brand/spawnitems_256.png --out assets/app.ico

* Each size is resampled separately with LANCZOS and embedded as its own frame,
  so 16x16 / 24x24 stay crisp.
* Non-square sources are padded (not stretched) to a square canvas.
* Deterministic: same input -> byte-identical .ico (no timestamps in ICO files).
* Build-only: Pillow is NOT a runtime dependency of the app.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    sys.exit("make_icon.py: Pillow fehlt -> pip install pillow (siehe pkg/requirements-build.txt)")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCES = [ROOT / "assets" / "brand" / "spawnitems_256.png", ROOT / "assets" / "app.png"]
# 20/40 are used by Windows at 125 % DPI scaling, 64 for some Explorer views.
ICO_SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]


def _square(img: Image.Image) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size
    if w == h:
        return img
    side = max(w, h)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(img, ((side - w) // 2, (side - h) // 2))
    return canvas


def find_source(src: Path | None = None) -> Path:
    for cand in ([Path(src)] if src else []) + DEFAULT_SOURCES:
        if cand.is_file():
            return cand
    raise SystemExit("make_icon.py: kein Logo gefunden (assets/brand/spawnitems_256.png oder assets/app.png)")


def build_ico(src: Path | None, out: Path) -> Path:
    src = find_source(src)
    base = _square(Image.open(src))
    print(f"[make_icon] Quelle: {src} ({base.size[0]}x{base.size[1]})")
    if base.size[0] < 256:
        print("[make_icon] Warnung: Quelle < 256 px, grosse Icon-Groessen werden hochskaliert")
    frames = [base.resize((s, s), Image.Resampling.LANCZOS) for s in ICO_SIZES]
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    frames[-1].save(out, format="ICO", sizes=[(s, s) for s in ICO_SIZES], append_images=frames[:-1])
    with Image.open(out) as check:
        got = sorted(check.info.get("sizes", set()))
    print(f"[make_icon] {out} geschrieben, Groessen: {got}")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", type=Path, default=None, help="PNG logo (default: assets/brand/spawnitems_256.png)")
    ap.add_argument("--out", type=Path, default=Path("build/app.ico"))
    a = ap.parse_args(argv)
    build_ico(a.src, a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
