"""组装普通配方、品质分支和锻造掉落，提供可选的 CSV 视图。"""

import csv
from collections import defaultdict
from pathlib import Path

from src.data.home_recipe_ids import RECIPE_IDS
from tools.home.tables import HomeTables, ids, parts

SUPPORTED_RECIPE_IDS = frozenset(RECIPE_IDS.values())


class RecipeCatalog:
    def __init__(self, tables: HomeTables, production_groups: dict):
        self.tables = tables
        self.production_groups = production_groups
        self.choices = defaultdict(list)
        for row in tables.rows("products_material_group"):
            (entry,) = tables.items(row["material"])
            self.choices[row["materialGroupId"]].append(entry)
        self.food_groups = {r["id"]: parts(r["includeItems"]) for r in tables.rows("food_material_group")}
        self.quality = {}
        for row in tables.rows("products_multi_quality"):
            for grade, product_id in parts(row["productId"]):
                if product_id in self.quality:
                    raise ValueError(f"重复品质配方 {product_id}")
                self.quality[product_id] = (row, grade)
        self.drops = defaultdict(list)
        for row in tables.rows("drop"):
            self.drops[row["dropId"]].append(row)

    def build(self) -> dict:
        recipes, skipped = self.recipes()
        forging = list(self.forging_recipes())
        if not forging:
            raise ValueError("缺少锻造配方，取消更新")
        return {"skipped_empty_product_rows": skipped, "recipes": recipes, "forging_recipes": forging}

    def ingredients(self, row, quality=None):
        ingredients = self.tables.items(row["material"])
        for group in ids(row["materialSelect"]):
            if not self.choices[group]:
                raise ValueError(f"找不到可选原料组 {group}")
            ingredients.append({"material_group": group, "options": [dict(item) for item in self.choices[group]]})
        if quality:
            for field in ("calculateNeedMaterial", "uncalculateNeedMaterial"):
                for group, count in parts(quality[field]):
                    options = [
                        {**self.tables.item(3, ident, count), "grade": grade}
                        for ident, grade in self.food_groups[group]
                    ]
                    if not options:
                        raise ValueError(f"料理原料组 {group} 为空")
                    ingredients.append(
                        {"food_group": group, "affects_quality": field == "calculateNeedMaterial", "options": options}
                    )
        if not ingredients:
            raise ValueError(f"配方 {row['id']} 没有原料")
        return ingredients

    def _base(self, row, seconds: int, quality=None):
        if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds <= 0:
            raise ValueError(f"配方 {row['id']} 的生产时间无效 {seconds}")
        for field, minimum in (("numberLimit", 1), ("satietyScore", 0)):
            value = row.get(field)
            if type(value) is not int or value < minimum:
                raise ValueError(f"配方 {row['id']} 的 {field} 无效 {value}")
        groups = ids(row["group"])
        buildings = [b for group in groups for b in self.production_groups.get(group, [])]
        quick = bool(row.get("isQuickProduct"))
        if any(g and g not in self.production_groups for g in groups) and not quick:
            raise ValueError(f"配方 {row['id']} 的生产组未映射建筑 {groups}")
        return {
            "id": row["id"],
            "groups": groups,
            "buildings": buildings,
            "portable": quick,
            "seconds": seconds,
            "batch_limit": row["numberLimit"],
            "satiety_cost": row["satietyScore"],
            "ingredients": self.ingredients(row, quality),
        }

    def recipes(self):
        """Group the game's products rows into recipes while retaining each output's source row."""
        recipes = {}
        skipped = []
        for row in sorted(self.tables.rows("products"), key=lambda r: r["id"]):
            if not row["rewardId"] and not row["type"]:
                skipped.append(row["id"])
                continue
            (output,) = self.tables.items(row["rewardId"])
            quality, grade = self.quality.get(row["id"], (None, None))
            key = ("quality", quality["id"]) if quality else ("single", row["id"])
            if key not in recipes:
                recipe = self._base(row, row["time"], quality)
                recipe["name"] = (
                    self.tables.name("products_multi_quality", quality["id"]) if quality else output["name"]
                )
                recipe["tab_id"] = row["tabId"]
                if quality:
                    recipe["quality_id"] = quality["id"]
                if output["type"] == 3 and row["id"] in SUPPORTED_RECIPE_IDS:
                    recipe["icon"] = self.tables.icon(output["type"], output["id"])
                recipe["outputs"] = []
                recipes[key] = recipe
            recipe = recipes[key]
            if quality:
                if (
                    recipe["groups"] != ids(row["group"])
                    or recipe["tab_id"] != row["tabId"]
                    or recipe["portable"] != bool(row.get("isQuickProduct"))
                    or recipe["seconds"] != row["time"]
                    or recipe["batch_limit"] != row["numberLimit"]
                    or recipe["satiety_cost"] != row["satietyScore"]
                    or ("icon" in recipe and recipe["icon"] != self.tables.icon(output["type"], output["id"]))
                    or recipe["ingredients"] != self.ingredients(row, quality)
                ):
                    raise ValueError(f"不同品质的配方结构不一致 {row['id']}")
                output["grade"] = grade
            output["product_id"] = row["id"]
            recipe["outputs"].append(output)
        seen = {out["product_id"] for r in recipes.values() for out in r["outputs"]}
        if self.quality.keys() - seen or len(seen) + len(skipped) != len(self.tables.rows("products")):
            raise ValueError("配方 ID 重复或品质配方缺失")
        return list(recipes.values()), skipped

    def drop_items(self, drop_id, parents=(), weight_num: int = 1, weight_den: int = 1):
        rows = self.drops[drop_id]
        if drop_id in parents or not rows:
            raise ValueError(f"锻造掉落表缺失或循环引用 {drop_id}")
        weights = [int(row.get("weight", 1)) for row in rows]
        total_weight = sum(weights)
        if total_weight <= 0:
            raise ValueError(f"锻造掉落表权重无效 {drop_id}")
        for row, weight in zip(rows, weights, strict=True):
            if weight <= 0:
                continue
            next_num = weight_num * weight
            next_den = weight_den * total_weight
            if self.tables.reward_tables[row["type"]] == "drop":
                yield from self.drop_items(row["itemId"], (*parents, drop_id), next_num, next_den)
            else:
                item = self.tables.item(row["type"], row["itemId"], row["minValue"])
                if row["minValue"] != row["maxValue"]:
                    item["max_count"] = row["maxValue"]
                item.update(self.tables.accessory_metadata(row["type"], row["itemId"]))
                item["weight_bps"] = round(next_num * 10000 / next_den)
                yield item

    def _with_icon(self, item: dict) -> dict:
        return {**item, "icon": self.tables.icon(item["type"], item["id"])}

    def _slot_with_icons(self, slot: dict) -> dict:
        if "options" in slot:
            return {**slot, "options": [self._with_icon(option) for option in slot["options"]]}
        return self._with_icon(slot)

    def forging_recipes(self):
        for row in self.tables.rows("accessory_product"):
            icon = (row.get("pic") or "").split(",")[0].strip()
            if not icon:
                raise ValueError(f"锻造配方 {row['id']} 缺少图标")
            base = self._base(row, row["time"] * 60)
            # accessory_product.time records crafting duration in minutes.
            yield {
                **base,
                "ingredients": [self._slot_with_icons(slot) for slot in base["ingredients"]],
                "name": self.tables.name("accessory_product", row["id"]),
                "icon": icon,
                "difficulty": row["difficulty"],
                "targeting_cost": [self._with_icon(item) for item in self.tables.items(row["locateCost"])],
                "drop_id": row["dropId"],
                "possible_outputs": [self._with_icon(item) for item in self.drop_items(row["dropId"])],
            }


def write_csv(data: dict, dest: Path) -> None:
    def label(item):
        return f"{item['name']}×{item['count']}"

    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow(
            [
                "来源",
                "配方 ID",
                "配方",
                "建筑或方式",
                "原料（每组任选其一）",
                "锻造难度",
                "定向附加消耗",
                "产出或可能掉落",
                "单次生产上限",
                "饱腹值消耗",
            ]
        )
        for table, recipes in (("products", data["recipes"]), ("accessory_product", data["forging_recipes"])):
            for r in recipes:
                places = [b["name"] for b in r["buildings"]]
                if r["portable"]:
                    places.append("快捷生产")
                inputs = [
                    " / ".join(label(option) for option in item.get("options", [item])) for item in r["ingredients"]
                ]
                writer.writerow(
                    [
                        table,
                        r["id"],
                        r["name"],
                        "、".join(places) or "未配置生产建筑",
                        "；".join(inputs),
                        r.get("difficulty", ""),
                        "、".join(map(label, r.get("targeting_cost", []))),
                        "、".join(map(label, r.get("outputs") or r["possible_outputs"])),
                        r["batch_limit"],
                        r["satiety_cost"],
                    ]
                )
