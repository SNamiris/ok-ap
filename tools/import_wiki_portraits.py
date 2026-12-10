"""从 Bilibili 蓝色星原 WIKI 导入角色头像到 assets/char_portraits/ 作为内置识别参考模板。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.image.team_portraits import PORTRAIT_SIZE  # noqa: E402

WIKI_API = (
    "https://wiki.biligame.com/ap/api.php?action=query&list=allimages&aiprefix=Tex_icon_hero_m_&ailimit=50&format=json"
)
OUTPUT_DIR = Path("assets/char_portraits")

WIKI_ICON_TO_CHAR: dict[str, tuple[str, str]] = {
    "Tex_icon_hero_m_101003.png": ("HanYouyou", "HanYouyou.png"),
    "Tex_icon_hero_m_101007.png": ("Pengpeng", "Pengpeng.png"),
    "Tex_icon_hero_m_101008.png": ("Peipei", "Peipei.png"),
    "Tex_icon_hero_m_101010.png": ("TushanXiaoyu", "TushanXiaoyu.png"),
    "Tex_icon_hero_m_101014.png": ("LanXiangzi", "LanXiangzi.png"),
    "Tex_icon_hero_m_102001.png": ("Lily", "Lily.png"),
    "Tex_icon_hero_m_103002.png": ("Ruby", "Ruby.png"),
    "Tex_icon_hero_m_104001.png": ("MinamotoChiyo", "MinamotoChiyo.png"),
    "Tex_icon_hero_m_107001.png": ("Symphoria", "Symphoria.png"),
    "Tex_icon_hero_m_107002.png": ("Metsa", "Metsa.png"),
    "Tex_icon_hero_m_107003.png": ("Abby", "Abby.png"),
    "Tex_icon_hero_m_108001.png": ("Terara", "Terara.png"),
    "Tex_icon_hero_m_108002.png": ("Luruka", "Luruka.png"),
    "Tex_icon_hero_m_108003.png": ("Mitty", "Mitty.png"),
    "Tex_icon_hero_m_108005.png": ("Katalua", "Katalua.png"),
    "Tex_icon_hero_m_109001.png": ("Morwyn", "Morwyn.png"),
    "Tex_icon_hero_m_109002.png": ("Shalle", "Shalle.png"),
    "Tex_icon_hero_m_111001.png": ("Faridah", "Faridah.png"),
    "Tex_icon_hero_m_112001.png": ("Cathbelle", "Cathbelle.png"),
    "Tex_icon_hero_m_112002.png": ("Anais", "Anais.png"),
    "Tex_icon_hero_m_199001.png": ("Starborn", "Starborn.png"),
    "Tex_icon_hero_m_199002.png": ("Starborn", "Starborn_2.png"),
    "Tex_icon_hero_m_199003.png": ("Nono", "Nono.png"),
    "Tex_icon_hero_m_199008.png": ("Maple", "Maple.png"),
}

CROP_OVERRIDES: dict[str, tuple[int, int, int, int]] = {
    "Tex_icon_hero_m_101008.png": (72, 15, 212, 155),  # Peipei (266x238)
    "Tex_icon_hero_m_101014.png": (63, 35, 203, 175),  # LanXiangzi (258x262)
    "Tex_icon_hero_m_199008.png": (75, 48, 215, 188),  # Maple (279x271)
}


def _fetch_bytes(url: str) -> bytes:
    return subprocess.check_output(["curl.exe", "-sS", "-L", "-A", "Mozilla/5.0", url])


def _crop_portrait(raw_bytes: bytes, crop_box: tuple[int, int, int, int] | None = None) -> np.ndarray:
    img = cv2.imdecode(np.frombuffer(raw_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
    if img is None:
        raise ValueError("Failed to decode downloaded wiki image")
    if img.ndim == 3 and img.shape[2] == 4:
        bgr = img[:, :, :3].astype(np.float32)
        alpha = img[:, :, 3:4].astype(np.float32) / 255.0
        comp = (bgr * alpha + 220.0 * (1.0 - alpha)).astype(np.uint8)
    else:
        comp = img[:, :, :3]
    h, w = comp.shape[:2]
    if crop_box is None:
        x1, y1 = round(w * 100 / 336), round(h * 83 / 336)
        x2, y2 = round(w * 237 / 336), round(h * 220 / 336)
    else:
        x1, y1, x2, y2 = crop_box
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
    crop = comp[y1:y2, x1:x2]
    return cv2.resize(crop, (PORTRAIT_SIZE, PORTRAIT_SIZE), interpolation=cv2.INTER_AREA)


def main() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.loads(_fetch_bytes(WIKI_API).decode("utf-8"))
    urls = {item["name"]: item["url"] for item in payload["query"]["allimages"]}

    index: dict[str, str] = {}
    for wiki_name, (char_name, out_name) in WIKI_ICON_TO_CHAR.items():
        if wiki_name not in urls:
            raise KeyError(f"Missing wiki icon: {wiki_name}")
        portrait = _crop_portrait(_fetch_bytes(urls[wiki_name]), CROP_OVERRIDES.get(wiki_name))
        ok, png = cv2.imencode(".png", portrait)
        if not ok:
            raise ValueError(f"Failed to encode {out_name}")
        (OUTPUT_DIR / out_name).write_bytes(png.tobytes())
        index[out_name] = char_name
        print(f"imported {out_name} -> {char_name}")

    (OUTPUT_DIR / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {len(index)} portraits to {OUTPUT_DIR}")


if __name__ == "__main__":
    main()
