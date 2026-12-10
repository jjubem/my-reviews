#!/usr/bin/env python3
"""Write the app launcher icons into a Capacitor Android project's res folder.

Usage: python3 tools/make_icons.py icon.png android/app/src/main/res
"""
import os
import sys

from PIL import Image, ImageDraw

BG = (0xF8, 0xF8, 0xF7)
DENSITIES = {
    "mdpi": (48, 108),
    "hdpi": (72, 162),
    "xhdpi": (96, 216),
    "xxhdpi": (144, 324),
    "xxxhdpi": (192, 432),
}
FOREGROUND_RATIO = 0.68


def rounded(img, size):
    big = img.resize((size * 4, size * 4), Image.LANCZOS).convert("RGBA")
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    big.putalpha(mask)
    return big.resize((size, size), Image.LANCZOS)


def foreground(img, size):
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    inner = int(round(size * FOREGROUND_RATIO))
    art = img.resize((inner, inner), Image.LANCZOS).convert("RGBA")
    off = (size - inner) // 2
    canvas.paste(art, (off, off), art)
    return canvas


def main():
    src_path = sys.argv[1] if len(sys.argv) > 1 else "icon.png"
    res_dir = sys.argv[2] if len(sys.argv) > 2 else "android/app/src/main/res"
    src = Image.open(src_path).convert("RGB")

    written = []
    for density, (legacy, fg) in DENSITIES.items():
        folder = os.path.join(res_dir, "mipmap-" + density)
        if not os.path.isdir(folder):
            print("skip (missing):", folder)
            continue
        targets = {
            "ic_launcher.png": src.resize((legacy, legacy), Image.LANCZOS),
            "ic_launcher_round.png": rounded(src, legacy),
            "ic_launcher_foreground.png": foreground(src, fg),
            "ic_launcher_background.png": Image.new("RGB", (fg, fg), BG),
        }
        for name, image in targets.items():
            path = os.path.join(folder, name)
            image.save(path)
            written.append(path)

    values = os.path.join(res_dir, "values")
    os.makedirs(values, exist_ok=True)
    with open(os.path.join(values, "ic_launcher_background.xml"), "w", encoding="utf-8") as f:
        f.write(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            "<resources>\n"
            '    <color name="ic_launcher_background">#F8F8F7</color>\n'
            "</resources>\n"
        )

    anydpi = os.path.join(res_dir, "mipmap-anydpi-v26")
    os.makedirs(anydpi, exist_ok=True)
    adaptive = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
        '    <background android:drawable="@color/ic_launcher_background" />\n'
        '    <foreground android:drawable="@mipmap/ic_launcher_foreground" />\n'
        "</adaptive-icon>\n"
    )
    for name in ("ic_launcher.xml", "ic_launcher_round.xml"):
        with open(os.path.join(anydpi, name), "w", encoding="utf-8") as f:
            f.write(adaptive)

    print("wrote %d icon files from %s" % (len(written), src_path))


if __name__ == "__main__":
    main()
