"""解码本轮引用的纹理，在暂存目录中生成无损图标和预计算建筑模板。"""

import re
from contextlib import contextmanager
from pathlib import Path

import cv2
import numpy as np

from src.image.home_buildings import compile_building_template, decode_building_template
from tools.game_assets import configure_unitypy, decode_texture2d
from tools.game_cdn import GameResources
from tools.home.output import ITEMS, TEMPLATES

ICON_DIRECTORY = "UI/Icon/Item/"
EQUIPMENT_ICON_DIRECTORY = "UI/Icon/EquipmentItem/"
CURRENCY_ICON_DIRECTORY = "UI/Icon/Currency/"
ICON_DIRECTORIES = (ICON_DIRECTORY, EQUIPMENT_ICON_DIRECTORY, CURRENCY_ICON_DIRECTORY)
BUILDING_DIRECTORY = "UI/Icon/HomeBuilding/"
ANIMATION_DIRECTORY = "UI/Texture/FrameTexture/"
ICON_SIZE = 252


class HomeTextures:
    """Decode only referenced textures. Full-size building art never needs to be written to disk."""

    def __init__(self, resources: GameResources):
        self.resources = resources
        self.unity = configure_unitypy()
        self.roots = {
            **dict.fromkeys(ICON_DIRECTORIES, "Assets/Arts/"),
            BUILDING_DIRECTORY: "Assets/Arts/",
            ANIMATION_DIRECTORY: "Assets/ResourcesAssets/",
        }
        self.assets = {}
        self.item_sources: dict[Path, str] = {}

    @contextmanager
    def _image(self, name, prefix):
        if not re.fullmatch(prefix + r"[\w-]+\.png", name):
            raise ValueError(f"未知的家园纹理路径 {name}")
        root = self.roots[prefix]
        if prefix not in self.assets:
            self.assets[prefix] = self.resources.assets_by_prefix(root + prefix)
        asset = self.assets[prefix][root + name]
        with decode_texture2d(self.unity, self.resources.read_bundle(asset), name) as image:
            if image.mode != "RGBA" or not image.getbbox():
                raise ValueError(f"无效的家园纹理 {name} {image.mode}")
            yield image

    def item(self, name: str, folder: Path) -> str:
        prefix = next((p for p in ICON_DIRECTORIES if name.startswith(p)), ICON_DIRECTORY)
        if not re.fullmatch(prefix + r"[\w-]+\.png", name):
            raise ValueError(f"未知的家园纹理路径 {name}")
        file = folder / Path(name).with_suffix(".webp").name
        if (previous := self.item_sources.get(file)) is not None and previous != name:
            raise ValueError(f"物品图标文件名冲突 {file.name}: {previous} vs {name}")
        if not file.exists():
            with self._image(name, prefix) as image:
                if image.size != (ICON_SIZE, ICON_SIZE):
                    raise ValueError(f"物品图标尺寸变化 {name} {image.size}")
                # Keep RGB values under zero alpha. The matcher resizes before applying the alpha mask.
                image.save(file, format="WEBP", lossless=True, exact=True, method=4)
                decoded = cv2.imdecode(np.fromfile(file, np.uint8), cv2.IMREAD_UNCHANGED)
                if decoded is None or not np.array_equal(decoded, cv2.cvtColor(np.asarray(image), cv2.COLOR_RGBA2BGRA)):
                    raise ValueError(f"物品图标无损校验失败 {name}")
        self.item_sources[file] = name
        return file.name

    def sprites(self, icon, animation):
        with self._image(icon, BUILDING_DIRECTORY) as image:
            idle = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGBA2BGRA)
        if not animation:
            return [idle]
        name = animation["image"]
        cols, rows, count = animation["columns"], animation["rows"], animation["frames"]
        with self._image(name, ANIMATION_DIRECTORY) as image:
            if min(cols, rows, count) < 1 or count > cols * rows or image.width % cols or image.height % rows:
                raise ValueError(f"建筑动画尺寸或帧数变化 {name} {image.size} {animation}")
            sheet = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGBA2BGRA)
            w, h = image.width // cols, image.height // rows
        # Static icons have extra transparent padding above and to the right.
        frames = [idle[-h:, :w]]
        for index in range(count):
            x, y = index % cols * w, index // cols * h
            cell = sheet[y : y + h, x : x + w]
            if not cell[:, :, 3].any():
                raise ValueError(f"建筑动画空帧 {name} {index}")
            frames.append(cell)
        return frames

    def export(
        self,
        stage: Path,
        recipes: list[dict],
        buildings: dict,
        items: dict,
        forging_recipes: list[dict] | tuple[dict, ...] = (),
    ) -> None:
        """各表共用暂存目录。将源纹理路径替换为已校验的图标或模板文件名。"""
        self.item_sources.clear()
        icons = stage / ITEMS
        templates = stage / TEMPLATES
        for folder in (icons, templates):
            folder.mkdir(parents=True)
        for recipe in recipes:
            if icon := recipe.get("icon"):
                recipe["icon"] = self.item(icon, icons)
        for recipe in forging_recipes:
            if icon := recipe.get("icon"):
                recipe["icon"] = self.item(icon, icons)
            for slot in recipe.get("ingredients", ()):
                for option in slot.get("options", (slot,)):
                    if icon := option.get("icon"):
                        option["icon"] = self.item(icon, icons)
            for entry in (*recipe.get("targeting_cost", ()), *recipe.get("possible_outputs", ())):
                if icon := entry.get("icon"):
                    entry["icon"] = self.item(icon, icons)

        compiled = {}
        for building in buildings.values():
            if preview := building.get("preview_icon"):
                building["preview_icon"] = self.item(preview, icons)
            if not (icon := building.pop("icon", None)):
                continue
            animation = building.pop("animation", None)
            if icon not in compiled:
                ref, data = compile_building_template(self.sprites(icon, animation))
                decode_building_template(ref, data)
                (templates / ref.name).write_bytes(data)
                compiled[icon] = animation, ref
            previous, ref = compiled[icon]
            if previous != animation:
                raise ValueError(f"建筑动画分帧不一致 {icon}")
            building.update(template=ref.name, animation_frames=ref.frames)
        if not compiled or not any(icons.iterdir()):
            raise ValueError("缺少家园纹理，取消更新")

        for item in items.values():
            item["icon"] = self.item(item["icon"], icons)
