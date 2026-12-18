#!/usr/bin/env python3
"""生成源仓库的图标素材（可重复执行）

    python3 scripts/make_assets.py

产出
    store/icons/livecontainer.png   512×512（优先用官方 1024 图标）
    store/icons/opaline.png         512×512（从 IPA 抽取后放大）
    store/icons/wraithgram.png      512×512
    store/icons/swiftssh.png        512×512
    store/icons/source-icon.png     512×512 源图标（自绘）
    store/icons/banner.png          1024×400 横幅（自绘 + 四个 App 图标）

注意
    IPA 里的图标是 Apple 的 CgBI 编码 PNG，通用解码器读不了，
    这里借 macOS 的 sips 转码（PIL 只能处理转码后的结果）。
    本脚本是本地一次性素材生成用；CI 的定时任务只跑 source_tool.py。
"""
from __future__ import annotations

import io
import os
import plistlib
import re
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

BASE = Path(__file__).resolve().parent.parent
ICONS = BASE / "store" / "icons"
PACKAGES = BASE / "packages"

ICON_SIZE = 512
BANNER_SIZE = (1024, 400)
GRADIENT_TOP = (10, 132, 255)
GRADIENT_BOTTOM = (0, 78, 190)

# bundle id → (包名关键字, 图标名正则)
APP_ICONS = {
    "com.kdt.livecontainer": ("LiveContainer", r"AppIcon60x60@2x\.png$|AppIcon76x76@2x~ipad\.png$"),
    "com.verback.YTLite": ("Opaline", r"AppIcon(Dark|Light)@3x\.png$|AppIcon76x76@2x~ipad\.png$"),
    "com.yyq.wraithgram": ("Wraithgram", r"WraithgramIcon@3x\.png$|WraithgramIconLargeIpad@2x\.png$"),
    "com.example.swiftssh": ("SwiftSSH", r"AppIcon76x76@2x~ipad\.png$|AppIcon60x60@2x\.png$"),
}
SLUG = {"com.kdt.livecontainer": "livecontainer", "com.verback.YTLite": "opaline",
        "com.yyq.wraithgram": "wraithgram", "com.example.swiftssh": "swiftssh"}

LC_ICON_URL = "https://raw.githubusercontent.com/LiveContainer/LiveContainer/main/screenshots/AppIcon1024.png"


def has_sips() -> bool:
    return shutil.which("sips") is not None


def sips_convert(src: Path, out: Path, size: int = ICON_SIZE) -> bool:
    """用 sips 把（可能是 CgBI 的）PNG 转成标准 PNG 并缩放到 size。"""
    if not has_sips():
        return False
    tmp = out.with_suffix(".raw.png")
    cmd = ["sips", "-s", "format", "png", "-Z", str(size), str(src), "--out", str(tmp)]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0 or not tmp.exists():
        return False
    tmp.replace(out)
    return True


def find_ipa(bundle_id: str) -> Path | None:
    if not PACKAGES.exists():
        return None
    for ipa in sorted(PACKAGES.glob("*.ipa")):
        try:
            with zipfile.ZipFile(ipa) as z:
                p = next((n for n in z.namelist() if re.match(r"^Payload/[^/]+\.app/Info\.plist$", n)), None)
                if not p:
                    continue
                if plistlib.loads(z.read(p)).get("CFBundleIdentifier") == bundle_id:
                    return ipa
        except Exception:
            continue
    return None


def pick_icon_name(ipa: Path, pattern: str) -> str | None:
    rx = re.compile(pattern)
    with zipfile.ZipFile(ipa) as z:
        cands = [(z.getinfo(n).file_size, n) for n in z.namelist()
                 if n.lower().endswith(".png") and rx.search(n)]
    if not cands:
        return None
    cands.sort(reverse=True)
    return cands[0][1]


def extract_to(ipa: Path, inner: str, dest: Path) -> bool:
    with zipfile.ZipFile(ipa) as z:
        dest.write_bytes(z.read(inner))
    return True


def save_square_pil(img: Image.Image, path: Path, size: int = ICON_SIZE) -> None:
    img = img.convert("RGBA")
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    scale = min(size / img.width, size / img.height)
    resized = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))), Image.LANCZOS)
    canvas.paste(resized, ((size - resized.width) // 2, (size - resized.height) // 2), resized)
    canvas.save(path, "PNG")
    print(f"  ✓ {path.relative_to(BASE)}  {size}×{size}")


def gradient(size: tuple[int, int]) -> Image.Image:
    w, h = size
    img = Image.new("RGB", (1, h))
    for y in range(h):
        t = y / max(1, h - 1)
        img.putpixel((0, y), tuple(int(GRADIENT_TOP[i] + (GRADIENT_BOTTOM[i] - GRADIENT_TOP[i]) * t) for i in range(3)))
    return img.resize((w, h), Image.BILINEAR)


def load_font(size: int) -> ImageFont.FreeTypeFont:
    for path in ["/System/Library/Fonts/PingFang.ttc",
                 "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
                 "/System/Library/Fonts/Helvetica.ttc"]:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size, index=0)
            except Exception:
                continue
    return ImageFont.load_default()


def make_source_icon(path: Path) -> None:
    size = ICON_SIZE
    base = gradient((size, size)).convert("RGBA")
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, size - 1, size - 1], radius=int(size * 0.22), fill=255)
    base.putalpha(mask)

    d = ImageDraw.Draw(base)
    cx = size // 2
    shaft_w = int(size * 0.075)
    top, mid = int(size * 0.20), int(size * 0.50)
    d.rounded_rectangle([cx - shaft_w, top, cx + shaft_w, mid - int(size * 0.06)],
                        radius=shaft_w, fill=(255, 255, 255, 255))
    head = int(size * 0.17)
    d.polygon([(cx - head, mid - int(size * 0.10)), (cx + head, mid - int(size * 0.10)), (cx, mid + int(size * 0.10))],
              fill=(255, 255, 255, 255))
    tray_w, tray_h = int(size * 0.30), int(size * 0.075)
    ty = int(size * 0.68)
    d.rounded_rectangle([cx - tray_w, ty, cx + tray_w, ty + tray_h], radius=tray_h, fill=(255, 255, 255, 255))
    d.rounded_rectangle([cx - tray_w, ty, cx - tray_w + int(size * 0.06), ty + int(size * 0.17)],
                        radius=int(size * 0.03), fill=(255, 255, 255, 255))
    d.rounded_rectangle([cx + tray_w - int(size * 0.06), ty, cx + tray_w, ty + int(size * 0.17)],
                        radius=int(size * 0.03), fill=(255, 255, 255, 255))
    base.save(path, "PNG")
    print(f"  ✓ {path.relative_to(BASE)}  {size}×{size}（自绘）")


def make_banner(path: Path, app_icons: list[Image.Image]) -> None:
    w, h = BANNER_SIZE
    img = gradient(BANNER_SIZE).convert("RGBA")
    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([w - 420, -160, w + 160, 420], fill=(255, 255, 255, 46))
    img = Image.alpha_composite(img, glow.filter(ImageFilter.GaussianBlur(60)))

    d = ImageDraw.Draw(img)
    d.text((64, 108), "我的 iOS 源", font=load_font(58), fill=(255, 255, 255, 255))
    d.text((66, 198), "每日自动检查上游更新",
           font=load_font(28), fill=(255, 255, 255, 214))

    x = w - 64 - len(app_icons) * 112
    for ic in app_icons:
        ic = ic.convert("RGBA").resize((88, 88), Image.LANCZOS)
        shadow = Image.new("RGBA", (96, 96), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle([4, 4, 92, 92], radius=20, fill=(0, 0, 0, 90))
        img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(6)), (x - 4, h // 2 - 44))
        img.alpha_composite(ic, (x, h // 2 - 44))
        x += 112
    img.save(path, "PNG")
    print(f"  ✓ {path.relative_to(BASE)}  {w}×{h}（自绘）")


def main() -> None:
    ICONS.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix="assets-"))
    rendered: list[Image.Image] = []

    print("生成 App 图标：")
    for bundle_id, (keyword, pattern) in APP_ICONS.items():
        out = ICONS / f"{SLUG[bundle_id]}.png"

        # LiveContainer 优先用官方 1024 图标
        if bundle_id == "com.kdt.livecontainer":
            try:
                raw = urllib.request.urlopen(LC_ICON_URL, timeout=30).read()
                src = tmpdir / "lc.png"
                src.write_bytes(raw)
                if sips_convert(src, out):
                    rendered.append(Image.open(out))
                    print(f"  ✓ {out.relative_to(BASE)}  512×512（官方 1024 图标）")
                    continue
            except Exception as e:
                print(f"  · 官方图标取不到（{e}），改用包内图标")

        ipa = find_ipa(bundle_id)
        if not ipa:
            print(f"  - 找不到 {bundle_id} 对应的包，跳过")
            continue
        inner = pick_icon_name(ipa, pattern)
        if not inner:
            print(f"  - {ipa.name} 里没抽到图标")
            continue
        src = tmpdir / f"{SLUG[bundle_id]}.png"
        extract_to(ipa, inner, src)
        if sips_convert(src, out):
            rendered.append(Image.open(out))
            print(f"  ✓ {out.relative_to(BASE)}  512×512（{inner.split('/')[-1]}）")
        else:
            print(f"  ! 缺少 sips，无法转换 {ipa.name} 的 CgBI 图标")

    print("生成源素材：")
    make_source_icon(ICONS / "source-icon.png")
    make_banner(ICONS / "banner.png", rendered[:4])
    shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    main()
